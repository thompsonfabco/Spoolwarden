"""A press that starts a job shows the end of that run only: the log of the job before it stays on the Hub until the new one's runner opens its own.

Real Hub page, real routes, real root helper and real job runner. Only systemd is replaced (`Units`): it begins the run late, never, or lets another
run take the log. Owns the page's side for each kind of page that starts a job; the Hub's naming of a run is in test_setup_job_start.py."""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from spoolwarden import config, reader_flash, reader_setup
from spoolwarden import helper as setup_helper
from spoolwarden.helper import _jobs as helper_jobs
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

pytestmark = pytest.mark.browser_audit  # every case drives a headless browser

OLD_RUN, OTHER_RUN = "a" * 32, "b" * 32      # the job before the press, and one that somebody else started
START_APPLY = helper_jobs._start_apply       # the real one: the page's fixture puts a stub in its place
STATIC = Path(setup_helper.__file__).resolve().parents[1]      # the product's own files


def _log(name: str, run: str | None, label: str, exit_code: int) -> str:
    """A finished log as a job runner leaves it; `run` None: an older release's runner."""
    return setup_helper.header(name) + "\n" + (f"==> run {run}\n" if run else "") + f"{label}\n\n==> finished (exit {exit_code})\n"


class Units:
    """systemd's part: a started unit runs the real job runner after `delay` seconds, with a small program in place of the job's command."""

    def __init__(self):
        self.delay, self.exit, self.begins = 3.0, 1, True
        self.instead = None                  # (seconds, text): another run's log that takes the place
        self.started, self.active, self.threads = [], set(), []
        self.real = subprocess.run

    def put(self, text: str) -> None:
        path = setup_helper.job_log()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def _job(self, unit: str, name: str) -> None:
        try:
            time.sleep(self.delay)
            if self.begins:
                setup_helper.run_job(name, [sys.executable, "-c", f"import time; print('NEW-RUN', flush=True); time.sleep(1.5); raise SystemExit({self.exit})"])
            if self.instead:
                time.sleep(self.instead[0])
                self.put(self.instead[1])
        finally:
            self.active.discard(unit)

    def run(self, cmd, **kw):
        if cmd[0] != "systemctl":
            return self.real(cmd, **kw)
        out = ""
        if cmd[1] == "start":
            unit, name = cmd[-1], cmd[-1].removeprefix(helper_jobs.JOB_PREFIX).removesuffix(".service")
            self.started.append(name)
            self.active.add(unit)
            self.threads.append(threading.Thread(target=self._job, args=(unit, name), daemon=True))
            self.threads[-1].start()
        elif cmd[1] == "list-units":
            out = "".join(f"{u} loaded activating start x\n" for u in self.active)
        elif cmd[1] == "show":
            out = "inactive\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")


@pytest.fixture
def units(hub_app, monkeypatch):  # noqa: F811
    u = Units()
    monkeypatch.setattr(helper_jobs, "_no_systemd", lambda: False)
    monkeypatch.setattr(helper_jobs, "_start_apply", START_APPLY)
    monkeypatch.setattr(subprocess, "run", u.run)
    yield u
    for t in u.threads:
        t.join(20)


# what the user sees while a press runs: every state of the strip with its line, every toast, every result line
WATCH = r"""
await pageUp();
await unlockWithCode();
const strip = $("#job"), log = $("#job-log");
const seen = [], logs = new Set(), toasts = new Set();
const look = () => {
  const now = [strip.dataset.state || "", $(".job__title", strip).textContent, $(".job__step", strip).textContent];
  if (strip.getClientRects().length && String(seen.at(-1)) !== String(now)) seen.push(now);
  if (strip.getClientRects().length) logs.add(log.textContent);
  for (const t of $$(".toast__text")) toasts.add(t.textContent);
};
const press = async (hash, find) => {
  location.hash = hash;
  const b = await until(find, "the button of " + hash);
  await sleep(300);
  (find() || b).click();
};
const sent = (path) => until(() => window.__calls.some((c) => c.key === "POST /setup/api/" + path && c.answer), "the request " + path);
const watching = setInterval(look, 40);
const ends = (states = ["done", "failed", "unknown"]) => until(() => states.includes(strip.dataset.state), "the end of the job", 600);
const report = async (extra = {}) => { await sleep(1200); look(); clearInterval(watching); return { seen, logs: [...logs], toasts: [...toasts], now: strip.dataset.state, ...extra }; };
const later = (ms) => { const real = Date.now; Date.now = () => real() + ms; };      // the page's clock, so a wait that has a limit is over
"""

ACTION = r"""() => $('main [data-action="%s"]:not([aria-disabled])')"""
TEXT = r"""() => btnIn($("main"), T("%s"))"""

# kind of page -> (the job, its address, how its button is found, the request it sends)
PRESSES = {
    "a job button": ("check", "#updates", TEXT % "updates_check", "job"),                        # setup_tabs.startJob: updates, pairing, the reader's update
    "a job button in Settings": ("library_update", "#settings/catalog", ACTION % "update-catalog", "job"),       # setup_settings_ui.runJob
    "an apply": ("apply", "#features", TEXT % "features_apply_again", "apply"),          # the Features section
    "a Hub report": ("report", "#logs", ACTION % "collect-report", "report"),
    "a job that a section waits for": ("backup", "#settings/backups", ACTION % "backup-now", "job"),       # waitJob: backups, corrections, forms
}


@pytest.mark.parametrize("before", ["a run", "an older release's run"])
@pytest.mark.parametrize("kind", PRESSES)
def test_a_press_never_shows_the_end_of_the_job_before(hub, units, tmp_path, kind, before):
    name, where, find, path = PRESSES[kind]
    if kind == "a job button in Settings":
        cfg = config.load()
        cfg["modules"]["library"] = True         # the Filament Catalog group has its buttons only with the Feature on
        config.save(cfg)
    units.put(_log(name, OLD_RUN if before == "a run" else None, "OLD-RUN", 0))
    page = drive(hub, tmp_path, "press", WATCH + f"""
await press({where!r}, {find}); await sent({path!r});
await ends(); if ({name!r} === "backup") await until(() => $("main").innerText.includes("Backup: failed. See the job panel."), "the section's own words");
return report();
""")
    assert units.started == [name], page
    states = [s[0] for s in page["seen"]]
    assert "done" not in states and states[-1] == page["now"] == "failed", page
    assert any(s[0] == "running" and s[2] == "Waiting for the job to start…" for s in page["seen"]), page
    assert not any("OLD-RUN" in text for text in page["logs"]) and any("NEW-RUN" in text for text in page["logs"]), page
    assert len(page["toasts"]) >= 1 and not any(t.endswith(": done.") for t in page["toasts"]), page


def test_a_good_run_after_a_failed_one_is_never_shown_as_failed(hub, units, tmp_path):
    units.exit = 0
    units.put(_log("backup", OLD_RUN, "OLD-RUN", 1))
    page = drive(hub, tmp_path, "good", WATCH + f"""
await press("#settings/backups", {ACTION % "backup-now"}); await sent("job");
await ends(); return report();
""")
    states = [s[0] for s in page["seen"]]
    assert "failed" not in states and page["now"] == "done", page


def test_a_settings_form_waits_for_its_own_apply(hub, units, tmp_path):
    units.put(_log("apply", OLD_RUN, "OLD-RUN", 0))
    page = drive(hub, tmp_path, "form", WATCH + r"""
location.hash = "#settings/network";
const field = await until(() => $('main input[name="station.url"]'), "the field");
const form = field.closest("form"), res = () => $(".group__foot .result", form).innerText.trim(), said = new Set();
typeInto(field, "https://station.example.net:5003");
const reading = setInterval(() => said.add(res()), 40);
$('[type="submit"]', form).click(); await sent("settings");
await ends(); await sleep(500); clearInterval(reading);
return report({ said: [...said] });
""")
    assert units.started == ["apply"], page
    assert page["now"] == "failed" and "done" not in [s[0] for s in page["seen"]], page
    assert not any(s.startswith("Saved: ") for s in page["said"]), page


def test_a_tag_reader_flash_on_the_hub_waits_for_its_own_job(hub, units, monkeypatch, tmp_path):
    """The section follows the job by itself, beside the strip."""
    monkeypatch.setattr(reader_setup, "find_readers", lambda: [reader_setup.Reader("/dev/ttyACM0", None, "ESP32-C3")])
    monkeypatch.setattr(reader_flash, "write_pending", lambda answers: None)
    cfg = config.load()
    cfg["web"] = {**cfg["web"], "public_url": "https://kit.example.net/filament"}
    config.save(cfg)
    units.put(_log("reader_setup", OLD_RUN, "==> step 5 of 5 Reaching the Hub", 0))
    units.delay = 18.0
    page = drive(hub, tmp_path, "flash", WATCH + r"""
location.hash = "#flash";
await until(() => $('main input[name="ssid"]'), "the section");
const onHub = $('main input[type="radio"][value="hub"]'); if (onHub && !onHub.checked) onHub.click();
for (const [k, v] of [["ssid", "workshop"], ["pass", "a long password"], ["again", "a long password"]]) typeInto($(`main input[name="${k}"]`), v);
const steps = new Set(), reading = setInterval(() => { for (const li of $$(".flash-steps li")) steps.add(li.dataset.state || "now"); }, 40);
await until(() => { const b = btnIn($("main"), T("flash_write_hub")); return b && b.getClientRects().length && b.getAttribute("aria-disabled") !== "true"; }, "the button");
btnIn($("main"), T("flash_write_hub")).click(); await sent("flash/server");
await sleep(16500);
const waitingSteps = [...steps], waitingState = strip.dataset.state;
await ends(); await until(() => $('.flash-steps li[data-state="failed"]'), "the failed step"); clearInterval(reading);
return report({ waitingSteps, waitingState });
""")
    assert units.started == ["reader_setup"], page
    assert "failed" not in page["waitingSteps"] and page["waitingState"] == "running", page
    assert page["now"] == "failed" and "done" not in [s[0] for s in page["seen"]], page


def test_a_port_change_waits_for_its_own_job_id(hub, tmp_path):
    """The strip beside a port change, whose job is named by its own id. The Hub's answers are made here: a real change would move the port."""
    page = drive(hub, tmp_path, "port", WATCH + r"""
let asked = 0;
const old = { seen: true, name: "port_change", run: OLD, running: false, exit: 0, lost: false, next: 8, text: "OLD-PORT", version: S.version };
window.__fake["GET /setup/api/job"] = (c) => {
  if (c.url.includes("job_id=")) return { json: { seen: false } };
  asked++;
  return { json: asked < 4 ? old : { ...old, run: NEW, exit: 1, next: 8, text: Number(new URL(c.url, location.href).searchParams.get("from")) ? "" : "NEW-PORT" } };
};
window.__fake["POST /setup/api/settings/port"] = () => ({ json: { ok: true, job: "port_change", job_id: NEW, port: 8444 } });
await press("#settings/network", () => $('main [data-action="change-port"]'));
const dlg = await until(() => $("dialog[open]"), "the question");
typeInto($("input[name=port]", dlg), "8444"); btnIn(dlg, T("port_change")).click();
await sent("settings/port"); await ends(); return report();
""".replace("OLD,", f'"{OLD_RUN}",').replace("NEW,", f'"{OTHER_RUN}",'))
    assert page["now"] == "failed" and "done" not in [s[0] for s in page["seen"]] and "OLD-PORT" not in page["logs"], page


# ----- a run that gives no result -----

NO_RESULT = "{title}: no result. The job did not start, or a newer job has replaced its log. Check the Logs section before you try again."


@pytest.mark.parametrize("before", ["a run", "no job yet", "another run instead"])
def test_a_run_that_never_starts_ends_in_a_message(hub, units, tmp_path, before):
    units.begins, units.delay = False, 1.0
    if before != "no job yet":
        units.put(_log("backup", OLD_RUN, "OLD-RUN", 0))
    if before == "another run instead":
        units.instead = (0.5, _log("backup", OTHER_RUN, "OTHER-RUN", 0))
    page = drive(hub, tmp_path, "never", WATCH + f"""
await press("#settings/backups", {ACTION % "backup-now"}); await sent("job");
await sleep(5000);
const waited = [strip.dataset.state, $(".job__step", strip).textContent];
later(61000);
await ends(["unknown"]);
await until(() => !$('[data-action="backup-now"]').hasAttribute("aria-busy"), "the button");
return report({{ waited, text: $("main").innerText, whole: !!btnIn(strip, T("job_show_whole_log")).getClientRects().length }});
""")
    assert page["waited"] == ["running", "Waiting for the job to start…"], page
    states = [s[0] for s in page["seen"]]
    assert "done" not in states and "failed" not in states and page["now"] == "unknown", page
    assert NO_RESULT.format(title="Backup") in page["text"] and "Backup: done" not in page["text"] and not page["whole"], page
    assert not any("OLD-RUN" in t or "OTHER-RUN" in t for t in page["logs"]), page


def test_a_run_replaced_before_its_end_was_read_is_not_given_the_other_runs_end(hub, units, tmp_path):
    """The log of the press is on screen, then another backup's log is there: the section says that it has no result, and the strip follows on."""
    units.delay = 0.5
    page = drive(hub, tmp_path, "replaced", WATCH + r"""
window.__patch["GET /setup/api/job"] = (j) => (window.__other && j.name ? { ...j, run: OTHER, running: false, exit: 0, next: 5, text: "OTHER" } : j);
await press("#settings/backups", FIND); await sent("job");
await until(() => log.textContent.includes("NEW-RUN"), "the run");
window.__other = true;
const box = await until(() => { const r = $$("main .result").find((x) => x.innerText.includes(": no result.")); return r && r.innerText.trim(); }, "the message");
return report({ box });
""".replace("OTHER,", f'"{OTHER_RUN}",').replace("FIND", ACTION % "backup-now"))
    assert NO_RESULT.format(title="Backup") in page["box"], page


# ----- a log of an older release's runner, which names no run -----

@pytest.mark.parametrize("newer", ["before the first piece", "between two pieces"])
def test_the_whole_log_of_an_unnamed_run_never_shows_a_newer_run(hub, monkeypatch, tmp_path, newer):
    from spoolwarden.setup_console import jobs
    path = tmp_path / "job.log"
    monkeypatch.setattr(setup_helper, "job_log", lambda: path)
    size = jobs.MAX_LOG + 500
    old, new = (_log("backup", run, (tag + "-HEAD\n").ljust(size, ".") + tag + "-TAIL", 0) for run, tag in ((None, "OLD"), (OTHER_RUN, "OTHER")))
    path.write_text(old, encoding="utf-8", newline="\n")
    real = jobs.view

    def view(start, *, with_text=True, whole=False):
        if whole and newer == "before the first piece":
            path.write_text(new, encoding="utf-8", newline="\n")
        out = real(start, with_text=with_text, whole=whole)
        if whole:
            path.write_text(new, encoding="utf-8", newline="\n")
        return out
    monkeypatch.setattr(jobs, "view", view)
    # once the page has the end of the run, the strip's next question waits: it would see the newer run and clear the message
    page = drive(hub, tmp_path, "unnamed", WATCH + r"""
await until(() => strip.dataset.state === "done", "the job on the Hub");
const button = btnIn(strip, T("job_show_whole_log"));
$(".chip--job").click(); button.click();
await until(() => $(".job__foot .result", strip).innerText.trim(), "the message");
return report({ notice: $(".job__foot .result", strip).innerText, text: log.textContent });
""", 'window.__patch["GET /setup/api/state"] = window.__patch["POST /setup/api/state"] = (j) => ({ ...j, apply: { ...j.apply, running: !window.__once && (window.__once = true) } });\n'
        'window.__patch["GET /setup/api/job"] = (j) => { if (j.name && !j.running) window.__hold["GET /setup/api/job"] ||= []; return j; };\n')
    assert "Another job has started since" in page["notice"] and "OLD-HEAD" in page["text"] and "OTHER" not in page["text"], page


# ----- every place -----

def test_every_place_that_starts_a_job_hands_over_the_run_it_started():
    """A fresh follow without the reply of its own request could only guess which run is meant."""
    found = {}
    for path in [*sorted((STATIC / "setup_static").glob("setup*.js")), *sorted((STATIC / "shared_static").glob("components*.js"))]:
        source = path.read_text(encoding="utf-8")
        calls = re.findall(r"followApply\(true[^;]*;|setting\(\"waitJob\"\)\([^;]*;|conf\.waitJob\([^;]*;", source)
        for call in calls:
            assert re.match(r"followApply\(true, (r|reply|started|\{ job_run)|.*\((r|reply)\.job_run\);", call), f"{path.name}: {call}"
            found[path.name] = found.get(path.name, 0) + 1
    assert found == {"setup_backup.js": 2, "setup_corrections.js": 2, "setup_features.js": 2, "setup_flash.js": 1, "setup_inventory_screens.js": 1,
                     "setup_logs.js": 1, "setup_settings_system.js": 1, "setup_settings_ui.js": 1, "setup_tabs.js": 1, "setup_voice.js": 1,
                     "components-forms.js": 1}, found
