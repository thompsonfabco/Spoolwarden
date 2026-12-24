"""T09-1, the two web pages: the setup page's Overview and the phone web app's "Hub at a glance" show the state of the
Hub's database, in a real headless browser. The answers are made by the server's own code (datastore_status) on records
of the test's own, and handed to the page by its fetch. Same skip rules as the page audit."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from test_console_core import app, helper  # noqa: F401 - the setup page's fixtures
from test_hub_page_audit import _missing, _node, hub_app  # noqa: F401
from test_hub_presets_ui import CODE, DRIVER, hub  # noqa: F401
from test_setup_page import client, env  # noqa: F401
from test_w01_t06_3 import posix_only
from test_web_app_audit import served_web  # noqa: F401

from spoolwarden import datastore_mode as dm, datastore_status as ds, readiness, shared_files
from spoolwarden.web import pages

ROOT = Path(__file__).resolve().parents[2]                  # the repository
TEXTS = json.loads((ROOT / "strings" / "en.json").read_text(encoding="utf-8"))    # the English catalogue
SHOTS = os.environ.get("SW_SHOTS_DIR")                      # set: also save a picture of each look (made-up data only)
LOOKS = [(390, "light"), (390, "dark"), (1280, "light"), (1280, "dark")]    # the widths and schemes asked for
RUNNING = ("running_migrating", "running_import", "running_unanswered", "public_migrating")    # a move goes on
SHOWN = os.environ.get("SW_SHOTS_CASE", "running_import")    # the case the pictures show
QUIET = ("home", "legacy_split", "enterprise_ok")           # the cases that are one line (plus the split Hub's offer)


def _words(key: str) -> str:
    return TEXTS[key].replace("{command}", "spoolwarden").replace("{check_unit}", TEXTS["check_unit_name"])


@pytest.fixture
def answers(tmp_path_factory) -> dict:
    """name -> the answer of the server's own code for every mode and reason. Made before the page's Hub starts, with a
    record folder of its own, which is put back before anything else looks at the record."""
    own = pytest.MonkeyPatch()
    path = tmp_path_factory.mktemp("answers") / "authority" / dm.RECORD_NAME
    own.setattr(dm, "record_path", lambda: path)
    dm.forget_cache()
    dm.ensure_folder()
    generation = [0]
    out: dict = {}

    def record(mode, **fields):
        generation[0] += 1
        ds.forget(path)
        with dm.record_lock():
            dm.write_record(dm.Record(mode, generation=generation[0], **fields))

    pg = dict(cutover_id="a" * 32)
    try:
        record(dm.HOME)
        out["home"] = ds.view()
        record(dm.LEGACY_SPLIT)
        out["legacy_split"] = ds.view()
        out["withheld"] = ds.withheld()
        record(dm.ENTERPRISE_PG, **pg)
        out["enterprise_ok"] = ds.view(ready=lambda: {"ready": True})
        for code in readiness.READY_REASONS:
            out[f"ready_{code}"] = ds.view(ready=lambda code=code: {"ready": False, "reason": code})
        out["hub_unanswered"] = ds.unanswered()
        record(dm.MIGRATING, earlier_mode=dm.LEGACY_SPLIT)
        out["public_migrating"] = ds.withheld()
        with ds.running():
            out["running_migrating"] = ds.view()
            ds.publish("import", run="a" * 8, done=3, total=10)
            out["running_import"] = ds.view()
            out["running_unanswered"] = ds.unanswered()
        out["stopped"] = ds.view()
        out["stopped_public"] = ds.withheld()
        for way, text in dm.WAY_OUT_ACTIONS.items():
            held = dm.ModeState(dm.RECOVERY_REQUIRED, "migration_interrupted", record_action=text)
            with pytest.MonkeyPatch.context() as patch:     # root's note of the one command is beside the record
                patch.setattr(dm, "read_mode", lambda path=None, held=held: held)
                out[f"interrupted_{way}"] = ds.view()
        for code in ("", *dm.RECORD_REASONS[1:]):
            record(dm.RECOVERY_REQUIRED, reason=code)
            out[f"record_{code or 'recovery'}"] = ds.view()
        record(dm.LEGACY_SPLIT)
        ds.publish("abandoned", run="b" * 8)
        out["abandoned"] = ds.view()
        path.write_text("<half")
        dm.forget_cache()
        out["record_unreadable"] = ds.view()
        path.unlink()
        dm.forget_cache()
        out["record_missing"] = ds.view()
    finally:
        own.undo()
        dm.forget_cache()
    return out


def _odd(answers: dict) -> dict:
    """Answers a page does not understand, or that are not a clean bill: none may read as "all well"."""
    home, pg = answers["home"], answers["enterprise_ok"]
    return {"other_format": {**home, "format": 2}, "no_reason": {k: v for k, v in home.items() if k != "reason"},
            "reason_not_text": {**home, "reason": 5}, "unknown_reason": {**home, "reason": "new_thing", "action_id": "new_thing"},
            "unknown_mode": {**home, "mode": "OTHER"}, "unknown_step": {**home, "progress": "available", "phase": "new", "observed_age_s": 1},
            "no_step": {**home, "progress": "available"}, "status_unavailable": {**home, "progress": "unavailable"},
            "failed_part": {**pg, "components": {**pg["components"], "schema": "failed"}},
            "no_parts": {**home, "components": None}, "empty": {}}


# the page's fetch answers the status from `say`; everything else goes to the Hub
PAGE = r"""
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
async function seen(look, what) { for (let i = 0; i < 300; i++) { const v = look(); if (v) return v; await wait(30); } throw new Error("waited for " + what + "; " + document.body.innerText.slice(0, 400)); }
const real = window.fetch, say = { body: null, status: 200, fail: false, hang: false, calls: 0 };
window.fetch = async (url, init) => {
  if (!String(url).includes("datastore-status")) return real(url, init);
  say.calls++;
  if (say.hang) return new Promise(() => {});
  if (say.fail) throw new TypeError("not reached");
  return new Response(JSON.stringify(say.body), { status: say.status, headers: { "Content-Type": "application/json" } });
};
const CASES = __CASES__;
say.body = CASES.home;
__OPEN__
const panel = await seen(() => { const p = document.querySelector("section.datastore"); return p && p.dataset.state !== "loading" ? p : null; }, "the database panel");
const snap = () => ({ state: panel.dataset.state, text: panel.innerText.replace(/\s+/g, " ").trim(),
  codes: [...panel.querySelectorAll("figure.code pre code")].map((c) => c.textContent),
  copies: panel.querySelectorAll('figure.code [data-action="copy"]').length,
  title: panel.querySelector("h2") ? panel.querySelector("h2").textContent : null,
  wide: panel.scrollWidth > panel.clientWidth + 1 });
const out = { cases: {} };
for (const [name, body] of Object.entries(CASES)) { say.body = body; await panel.refresh(); out.cases[name] = snap(); }
const later = Date.now;
const sleepFor = (s) => { Date.now = () => later() + s * 1000; };
const resume = async (state) => { const before = say.calls; document.dispatchEvent(new Event("visibilitychange")); await seen(() => say.calls > before && panel.dataset.state === state, "the read after the sleep (" + state + ")"); await wait(50); return snap(); };
// a running move, then silence: expected for an hour; the healthy line, then a sleep: it says its age
say.body = CASES.running_import; await panel.refresh();
say.fail = true; await panel.refresh(); out.silentRunning = snap();
sleepFor(7200); out.silentRunningLater = await resume("unreached");
Date.now = later; say.fail = false; say.body = CASES.stopped; await panel.refresh();
say.fail = true; await panel.refresh(); out.silentStopped = snap();
say.fail = false; say.body = CASES.home; await panel.refresh();
say.fail = true; sleepFor(8 * 3600); out.sleptSilent = await resume("unreached");
say.fail = false; out.sleptRead = await resume("ok");
// the healthy line says its age while the read after a sleep is still under way
Date.now = later; await panel.refresh(); say.hang = true; sleepFor(8 * 3600); document.dispatchEvent(new Event("visibilitychange")); await wait(50); out.sleptOld = snap();
say.hang = false; Date.now = later;
sleepFor(8 * 3600); window.dispatchEvent(new Event("pageshow")); await wait(100);
Date.now = later;
say.status = 403; say.body = { error: "you may not" }; await panel.refresh(); out.refused = snap();
say.status = 503; say.body = { error: "datastore_refused", code: "datastore_refused" }; await panel.refresh(); out.refused503 = snap();
say.status = 200; say.body = CASES.ready_schema_mismatch; await panel.refresh();
const copy = panel.querySelector('[data-action="copy"]'); copy.click();
out.copied = (await seen(() => panel.querySelector("figure.code .result").textContent, "what Copy says")).trim();
out.focusable = [...panel.querySelectorAll("button, pre")].every((e) => e.tabIndex >= 0);
document.documentElement.style.fontSize = "200%"; await wait(50);
out.largeWide = snap().wide;
document.documentElement.style.fontSize = "";
out.kept = panel.isConnected && document.querySelectorAll("section.datastore").length === 1;
const still = say.calls; await wait(16000); out.timerReads = say.calls - still;
say.body = CASES.__SHOW__; await panel.refresh(); panel.scrollIntoView();
return out;
"""

CONSOLE_OPEN = 'location.hash = "#overview";'      # the setup page's Overview
# opens the web app's "Hub at a glance" from its More sheet
WEB_OPEN = r"""(await seen(() => document.querySelector(".nav__more"), "More")).click();
(await seen(() => [...document.querySelectorAll("button.more__row")].find((b) => b.textContent.includes(__TITLE__)), "Hub at a glance")).click();"""


def _drive(url: str, tmp_path: Path, script: str, width: int, scheme: str, shot: str) -> dict:
    node = _node()
    if not node:
        _missing("the page driver needs Node 22 or later")
    file = tmp_path / "drive.js"
    file.write_text(script, encoding="utf-8")
    cmd = [node, str(DRIVER), "--url", url, "--script", str(file), "--width", str(width), "--scheme", scheme]
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        cmd += ["--shot", str(Path(SHOTS) / f"{shot}-{width}-{scheme}.png")]
    run = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=300)
    if run.returncode == 2 and "no Chrome, Edge or Chromium" in run.stderr:
        _missing("the page driver needs a Chrome, Edge or Chromium (set AUT5_BROWSER)")
    if run.returncode == 3:
        _missing("page driver: " + run.stderr.strip())
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout)


def _script(cases: dict, opening: str, show: str) -> str:
    return (PAGE.replace("__CASES__", json.dumps(cases)).replace("__OPEN__", opening).replace("__SHOW__", show)
            .replace("__CODE__", CODE))


def _check(page: dict, answers: dict) -> None:
    cases = page["cases"]
    for name, answer in answers.items():
        got = cases[name]
        assert "`" not in got["text"] and not got["wide"], name
        assert got["copies"] == len(got["codes"]), name
        mode = TEXTS["datastore_mode_" + answer["mode"].lower()]
        assert mode in got["text"], name
        if name in QUIET or name in ("withheld", "abandoned"):
            assert got["state"] == "ok" and got["title"] is None, name
            assert got["text"].startswith(TEXTS["datastore_ok"].replace("{mode}", mode)), name
            split = answer["mode"] == dm.LEGACY_SPLIT
            assert got["codes"] == (["sudo spoolwarden datastore migrate"] if split else []), name
            assert split or got["text"] == TEXTS["datastore_ok"].replace("{mode}", mode), name
            continue
        moving = name in RUNNING
        assert got["state"] == ("moving" if moving else "look") and got["title"] == TEXTS["datastore_title"], name
        assert "all well" not in got["text"], name
        assert (TEXTS["status_running"] if moving else TEXTS["status_needs_look"]) in got["text"], name
        if moving:      # a move that runs is waited for: no command to copy, and no "Needs a look"
            assert got["codes"] == [] and TEXTS["status_needs_look"] not in got["text"], name
            assert f"{TEXTS['datastore_web_todo']} Wait for the move to end" in got["text"], name
        if answer["reason"]:
            assert _words("datastore_status_reason_" + answer["reason"]) in got["text"], name
        assert TEXTS["datastore_web_todo"] in got["text"], name
        assert bool(got["codes"]) == bool(re.search(r"sudo |systemctl ", answer["action"])), name
        for command in got["codes"]:
            assert command in answer["action"], (name, command)
    for name in ("stopped", "stopped_public"):
        assert "sudo spoolwarden datastore migrate --resume" in cases[name]["codes"], name
    assert TEXTS["datastore_status_phase_import"] in cases["running_import"]["text"]
    assert "3 of 10" in cases["running_import"]["text"]
    assert TEXTS["datastore_web_wait"] not in cases["stopped"]["text"]
    listener = cases["ready_listener_pending"]["text"]
    assert f"{TEXTS['datastore_part_listener']}: {TEXTS['datastore_web_waiting']}" in listener
    assert TEXTS["datastore_web_failed"] not in listener
    assert f"{TEXTS['datastore_part_schema']}: {TEXTS['datastore_web_failed']}" in cases["ready_schema_mismatch"]["text"]
    for name, got in cases.items():
        if name not in answers:     # not understood, or not a clean bill
            assert got["state"] != "ok" and "all well" not in got["text"], name
    assert TEXTS["datastore_unreached_now"] in page["silentRunning"]["text"]
    assert TEXTS["datastore_expected"] in page["silentRunning"]["text"]
    assert TEXTS["status_running"] in page["silentRunning"]["text"]
    assert TEXTS["status_needs_look"] in page["silentRunningLater"]["text"]
    assert TEXTS["datastore_expected"] not in page["silentRunningLater"]["text"]
    assert re.search(r"said 2 h ago", page["silentRunningLater"]["text"])
    assert TEXTS["datastore_expected"] not in page["silentStopped"]["text"]
    assert re.search(r"said 8 h ago", page["sleptSilent"]["text"]) and page["sleptSilent"]["state"] == "unreached"
    assert page["sleptRead"]["state"] == "ok" and "ago" not in page["sleptRead"]["text"]
    assert page["sleptOld"]["state"] == "ok" and re.search(r"Read 8 h ago", page["sleptOld"]["text"])
    for got in (page["refused"], page["refused503"]):
        assert got["state"] == "silent" and TEXTS["datastore_no_word"] in got["text"]
        assert TEXTS["datastore_unreached_now"] not in got["text"]
    assert page["copied"] and page["focusable"] and not page["largeWide"]
    assert page["timerReads"] == 0
    assert page["kept"]      # a redraw of the section keeps the panel and asks nothing again


@posix_only
@pytest.mark.parametrize("width,scheme", LOOKS)
def test_the_setup_page_shows_every_state_of_the_database(answers, hub, tmp_path, width, scheme):
    cases = {**answers, **_odd(answers)}
    page = _drive(hub, tmp_path, _script(cases, CONSOLE_OPEN, SHOWN), width, scheme, "setup")
    _check(page, answers)


@posix_only
@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
@pytest.mark.parametrize("width,scheme", LOOKS)
def test_the_web_app_shows_every_state_of_the_database(answers, served_web, tmp_path, width, scheme):
    cases = {**answers, **_odd(answers)}
    opening = WEB_OPEN.replace("__TITLE__", json.dumps(TEXTS["hub_screen_title"]))
    page = _drive(served_web.url, tmp_path, _script(cases, opening, SHOWN), width, scheme, "web")
    _check(page, answers)


@posix_only
@pytest.mark.parametrize("mode, fields, reason", [
    (dm.MIGRATING, {"earlier_mode": dm.LEGACY_SPLIT}, "migrating"), (dm.RECOVERY_REQUIRED, {}, "recovery_required")])
def test_the_setup_page_that_cannot_open_still_says_mode_reason_and_what_to_do(app, tmp_path, mode, fields, reason):
    """No sign-in and no rights: the page in place of the setup page."""
    reader = client(app)
    path = tmp_path / "authority" / dm.RECORD_NAME
    with pytest.MonkeyPatch.context() as own:       # undone before the database harness looks at the record
        own.setattr(dm, "record_path", lambda: path)
        dm.forget_cache()
        dm.ensure_folder()
        with dm.record_lock():
            dm.write_record(dm.Record(mode, generation=1, **fields))
        reply = reader.get("/setup")
    dm.forget_cache()
    assert reply.status_code == 503 and "`" not in reply.text
    assert f"Mode: {TEXTS['datastore_mode_' + mode.lower()]}" in reply.text
    assert dm.REASONS[reason].replace("'", "&#x27;") in reply.text
    command = "<code>sudo spoolwarden datastore " in reply.text     # none for a move not known to have stopped
    assert command == (mode == dm.RECOVERY_REQUIRED)


def test_the_web_app_s_page_in_its_place_has_the_commands_to_copy(tmp_path, monkeypatch):
    """A refusal of a move that has stopped: the command that ends it, not "wait"."""
    monkeypatch.setattr(dm, "read_mode", lambda path=None: dm.ModeState(dm.MIGRATING, "migrating"))
    monkeypatch.setattr(ds, "stopped_move", lambda reason: (ds.REASONS[ds.STOPPED], ds.ACTIONS[ds.STOPPED]))
    refused = {"message": dm.REASONS["migrating"], "action": dm.ACTIONS["migrating"]}
    body = pages.db_unavailable(shared_files.load(), "/intake", refused)
    assert "`" not in body and "<code>sudo spoolwarden datastore migrate --resume</code>" in body
    assert f"Mode: {TEXTS['datastore_mode_migrating']}" in body


def test_a_command_of_a_text_is_code_and_nothing_else_is(tmp_path):
    assert ds.code_html("a `b <c>` d") == "a <code>b &lt;c&gt;</code> d"
    assert ds.code_html("update: sudo spoolwarden update") == "update: <code>sudo spoolwarden update</code>"


def test_the_web_app_keeps_the_panel_for_an_offline_start():
    worker = (ROOT / "server" / "spoolwarden" / "web" / "static" / "sw.js").read_text(encoding="utf-8")
    assert '"shared/datastore-status.js"' in worker
