"""The job strip's log belongs to the run on screen: a late piece of a log, a late poll and a late refusal of an older run.

Owns the page's side. The Hub's refusal of another run's log is covered by test_setup_job_log_run.py. Real Hub page and job strip;
the state answer says which job runs, and unless a test says otherwise the job routes are answered in the browser."""
from __future__ import annotations

import json

import pytest

from spoolwarden import helper as setup_helper
from spoolwarden.setup_console import jobs
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

pytestmark = pytest.mark.browser_audit  # every case drives a headless browser

# transport controls: fx.now is the job on the Hub, {name, run, text, left: polls it still runs, exit}; fx.refuse answers a whole-log read
ARM = r"""
const fx = window.fx = { now: null, refuse: null, sent: [] };
fx.a = { name: "backup", text: "PRIOR-BACKUP", left: 1, exit: 0 };
fx.now = fx.a;
window.__patch["GET /setup/api/state"] = window.__patch["POST /setup/api/state"] = (j) => ({ ...j, apply: { ...j.apply, name: fx.now.name, running: fx.now.left > 0 } });
if (window.__real) window.__patch["GET /setup/api/job"] = (j) => { fx.now.left = 0; return j; };
else {
  window.__fake["GET /setup/api/job"] = (c) => {
    const job = fx.now, from = Number(new URL(c.url, location.href).searchParams.get("from"));
    const running = job.left > 0;
    if (running) job.left--;
    return { json: { name: job.name, run: job.run, running, exit: running ? null : job.exit, next: job.text.length, text: job.text.slice(from), version: S.version } };
  };
  window.__fake["POST /setup/api/job/log"] = (c) => {
    const at = JSON.parse(c.body).from;
    fx.sent.push(at);
    if (fx.refuse) return fx.refuse;
    return { json: { text: fx.now.text.slice(at), next: fx.now.text.length } };
  };
}
"""

# the helpers every case uses: the strip as the user sees it, and a whole-log read whose answer is held
COMMON = r"""
await pageUp();
await unlockWithCode();
const fx = window.fx, strip = $("#job"), jobChip = $(".chip--job"), toggle = $(".job__toggle", strip), log = $("#job-log");
const LOG = "POST /setup/api/job/log", whole = () => btnIn(strip, T("job_show_whole_log")), notice = $(".job__foot .result", strip);
const closeButton = Array.from(strip.querySelectorAll("button")).find((b) => b.getAttribute("aria-label") === T("job_close"));
const wholeButton = whole();
const view = () => ({ title: $(".job__title", strip).textContent, state: strip.dataset.state, step: $(".job__step", strip).textContent,
  strip: !!strip.getClientRects().length, chip: jobChip.getAttribute("aria-label"), chipShown: !!jobChip.getClientRects().length,
  log: log.textContent, open: !!log.getClientRects().length, expanded: toggle.getAttribute("aria-expanded"),
  notice: notice.getClientRects().length ? notice.innerText.trim() : "", lock: SW.lock.state, prompt: !!$("dialog[open]"),
  focus: [document.activeElement.tagName, document.activeElement.className] });
const button = () => ({ busy: wholeButton.getAttribute("aria-busy"), disabled: wholeButton.getAttribute("aria-disabled") });
const ended = (state = "done") => until(() => strip.dataset.state === state && S.apply.running === false && !jobChip.hidden, "the end of the job");
const held = () => until(() => window.__hold[LOG]?.[0], "the held answer");
// a newer job starts on the Hub, and runs to its end on the page
const newer = async (job) => {
  fx.now = { left: 1, exit: 1, ...job };
  await refresh();
  await until(() => log.textContent === job.text, "the newer job");
  await until(() => ["failed", "done"].includes(strip.dataset.state) && !S.apply.running, "the end of the newer job");
  await sleep(300);
};
await ended();
jobChip.click();
"""


def _page(hub, tmp_path, name, body, arm=""):
    return drive(hub, tmp_path, name, COMMON + body, arm + ARM)


# ----- an older run's log arrives after a newer job has run -----

@pytest.mark.parametrize("held_piece", ["first", "last"])
@pytest.mark.parametrize("job,exit_code", [("backup", 0), ("backup", 1), ("check", 0)])
def test_a_late_log_never_changes_a_newer_job(hub, tmp_path, job, exit_code, held_piece):
    page = _page(hub, tmp_path, "late", r"""
const real = window.__fake[LOG];
window.__fake[LOG] = (c) => { if (HELD_LAST === (JSON.parse(c.body).from > 0)) window.__hold[LOG] ||= []; return real(c); };
whole().click();
const release = await held();
await newer({ name: "JOB", text: "CURRENT-JOB-LOG", exit: EXIT });
if (!log.hidden) toggle.click();
const before = view(), sent = fx.sent.length;
delete window.__hold[LOG]; window.__fake[LOG] = real;
release(); await sleep(1200);
const after = view();
await refresh(); await sleep(300);
return { before, after, later: view(), button: button(), asked: fx.sent.length - sent };
""".replace("HELD_LAST", json.dumps(held_piece == "last")).replace("JOB\"", job + '"').replace("EXIT", str(exit_code)))
    before = page["before"]
    assert before["log"] == "CURRENT-JOB-LOG" and before["state"] == ("failed" if exit_code else "done") and not before["open"], page
    assert page["after"] == page["later"] == before, page
    assert page["button"] == {"busy": None, "disabled": None} and page["asked"] == 0, page


@pytest.mark.parametrize("refusal", ["plain", "code"])
def test_a_late_refusal_says_and_asks_nothing_beside_a_newer_job(hub, tmp_path, refusal):
    page = _page(hub, tmp_path, "refused", r"""
fx.refuse = REFUSAL; window.__hold[LOG] = [];
whole().click();
const release = await held();
await newer({ name: "backup", text: "CURRENT-BACKUP" });
const before = view();
release(); await sleep(1200);
return { before, after: view(), button: button() };
""".replace("REFUSAL", json.dumps({"status": 409, "json": {"error": "log unavailable"}} if refusal == "plain"
                                  else {"status": 403, "json": {"error": "wrong code", "field": "code"}})))
    before = page["before"]
    assert before["state"] == "failed" and before["log"] == "CURRENT-BACKUP" and before["lock"] == "unlocked", page
    # a refused code still closes the unlock it was sent under
    assert page["after"] == {**before, "lock": "locked" if refusal == "code" else "unlocked"}, page
    assert page["button"] == {"busy": None, "disabled": None}, page


def test_a_whole_log_read_of_the_newer_job_is_not_ended_by_the_older_one(hub, tmp_path):
    page = _page(hub, tmp_path, "two_reads", r"""
window.__hold[LOG] = [];
whole().click();
const first = await held();
await newer({ name: "backup", text: "CURRENT-BACKUP" });
whole().click();
const second = await until(() => window.__hold[LOG][1], "the second read");
delete window.__hold[LOG];
first(); await sleep(500);
const between = { ...view(), ...button() };
second(); await until(() => !button().busy, "the end of the second read");
return { between, after: view() };
""")
    assert page["between"]["busy"] == "true" and page["between"]["log"] == "CURRENT-BACKUP", page
    assert page["after"]["log"] == "CURRENT-BACKUP" and page["after"]["open"], page


# ----- the user closes the log while it is being read -----

@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("act", ["collapse", "close"])
def test_a_log_closed_while_it_is_read_stays_closed(hub, tmp_path, act, refused):
    page = _page(hub, tmp_path, "closed", r"""
if (REFUSED) fx.refuse = { status: 409, json: { error: "log unavailable" } };
window.__hold[LOG] = [];
whole().click();
const release = await held();
delete window.__hold[LOG];
const control = ACT === "close" ? closeButton : toggle;
control.focus(); control.click(); await sleep(250);
const before = view();
release(); await sleep(1200);
return { before, after: view(), button: button() };
""".replace("REFUSED", json.dumps(refused)).replace("ACT", json.dumps(act)))
    before, after = page["before"], page["after"]
    assert not before["open"] and not after["open"], page
    if refused and act == "collapse":
        assert "log unavailable" in after["notice"], page
        after = {**after, "notice": before["notice"]}
    assert after == before and page["button"] == {"busy": None, "disabled": None}, page


def test_a_refusal_is_gone_after_the_log_was_read(hub, tmp_path):
    page = _page(hub, tmp_path, "recovered", r"""
fx.refuse = { status: 409, json: { error: "log unavailable" } };
whole().click(); await until(() => view().notice.includes("log unavailable"), "the refusal");
const refused = view();
fx.refuse = null;
whole().click(); await until(() => fx.sent.length === 3 && !button().busy, "the log"); await sleep(300);
return { refused, after: view() };
""")
    assert page["refused"]["log"] == page["after"]["log"] == "PRIOR-BACKUP", page
    assert page["after"]["notice"] == "" and page["after"]["open"], page


# ----- the polls that follow a job -----

def test_a_longer_log_of_the_same_job_is_followed_from_its_start(hub, tmp_path):
    """Between two polls one backup ended and the next one wrote more than the page had read: only the run id tells them apart."""
    page = _page(hub, tmp_path, "longer", r"""
fx.now = { name: "backup", run: "1", text: "FIRST-RUN", left: 3, exit: 0 };
await refresh(); await until(() => log.textContent === "FIRST-RUN", "the first run");
fx.now = { name: "backup", run: "2", text: "SECOND-RUN-WITH-MORE-TEXT", left: 2, exit: 0 };
await until(() => log.textContent.includes("MORE-TEXT"), "the second run"); await ended();
return view();
""")
    assert page["log"] == "SECOND-RUN-WITH-MORE-TEXT", page


def test_a_late_poll_of_an_older_job_is_not_shown_for_the_job_just_started(hub, tmp_path):
    page = _page(hub, tmp_path, "poll", r"""
const JOB = "GET /setup/api/job";
fx.now = { name: "backup", text: "OLDER-RUN", left: 9, exit: 0 };
await refresh(); await until(() => log.textContent === "OLDER-RUN", "the older job");
fx.now.text += "-TAIL"; window.__hold[JOB] = [];
const release = await until(() => window.__hold[JOB][0], "the held poll");
delete window.__hold[JOB];
fx.now = { name: "backup", text: "JUST-STARTED-WITH-MORE-TEXT", left: 2, exit: 0 };
const end = SW.setting("waitJob")();          // as a section does after it started a job
release();
const result = await Promise.race([end, sleep(15000).then(() => "no end")]);
return { ...view(), result };
""")
    assert page["log"] == "JUST-STARTED-WITH-MORE-TEXT" and page["result"] == {"state": "done"}, page


# ----- the Hub's own answers -----

RUNS = ("a" * 32, "b" * 32)      # two runs of the same job


def run_line(run: str) -> str:
    """The second line of a job's log, as the job runner writes it."""
    return f"==> run {run}\n"


def _log(label: str, size: int, exit_code: int, run: str) -> str:
    body = (setup_helper.header("backup") + "\n" + run_line(run) + label + "-HEAD\n").ljust(size, ".")
    return f"{body}{label}-TAIL\n==> finished (exit {exit_code})\n"


@pytest.mark.parametrize("newer", ["none", "same length", "longer", "shorter"])
def test_a_whole_log_never_holds_pieces_of_two_runs(hub, tmp_path, monkeypatch, newer):
    """The log is replaced after the Hub gave out its first piece, and the page has not seen the newer job yet."""
    path = tmp_path / "job.log"
    monkeypatch.setattr(setup_helper, "job_log", lambda: path)
    size = jobs.MAX_LOG + 500
    a = _log("A", size, 0, RUNS[0])
    b = {"none": a, "same length": _log("B", size, 0, RUNS[1]), "longer": _log("B", size + 99, 1, RUNS[1]), "shorter": _log("B", 200, 1, RUNS[1])}[newer]
    path.write_text(a, encoding="utf-8", newline="\n")
    real, pieces = jobs.view, []

    def view(start, *, with_text=True, whole=False):
        out = real(start, with_text=with_text, whole=whole)
        if whole:
            pieces.append(start)
            path.write_text(b, encoding="utf-8", newline="\n")
        return out
    monkeypatch.setattr(jobs, "view", view)
    page = _page(hub, tmp_path, "real", r"""
whole().click(); await until(() => view().notice || !button().busy, "the end of the read"); await until(() => !button().busy, "the button"); await sleep(400);
const shown = log.textContent;
return { ...view(), log: "", length: shown.length, head: shown.includes("A-HEAD"), tail: shown.includes("A-TAIL"), other: shown.includes("B-"), id: shown.includes("==> run ") };
""", "window.__real = true;\n")
    assert page["head"] and not page["other"] and not page["id"] and page["state"] == "done", page
    if newer == "none":
        assert page["tail"] and not page["notice"] and page["length"] == len(a) - len(run_line(RUNS[0])) and len(pieces) == 3, page
    else:
        assert "Another job has started since" in page["notice"] and len(pieces) == 2, page
