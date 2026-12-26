"""runtime-2 findings 2, 3 and 9 on the real Hub page at 320 and 1280 px: the top bar during a restart the page asked for,
the backup password question after Enterprise when the Hub is not answering yet, and the spacing of Production's tabs.
Transport controls: the Hub's answers are put in by the test (the test Hub must not restart or turn Enterprise on)."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import PROD_ARM, PROD_USER, drive

WIDTHS = (320, 1280)  # phone and desktop, px

RESTART_ARM = """
window.__away = false;
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: { ...(j.apply || {}), name: "apply", running: true } });
window.__fake["GET /setup/api/state"] = () => (window.__away ? { reject: true } : null);
window.__fake["GET /setup/api/job"] = () => (window.__away ? { reject: true }
  : { json: { name: "apply", running: true, exit: null, next: 1, text: "step\\n", version: S.version } });
"""  # an apply is running; while __away the Hub refuses the connection

RESTART_DRIVE = """
await pageUp();
const bar = () => $(".topbar__hub"), seen = () => ({ text: bar().textContent, state: bar().dataset.state || null });
window.__away = true;
await until(() => $(".shell[data-state=restarting]"), "the restart");
await refresh();
const waiting = seen();
const real = Date.now.bind(Date);
Date.now = () => real() + 600000;      // the restart has outlasted its limit
await until(() => $("#job").dataset.state === "late", "the late strip");
const late = seen();
Date.now = real;
window.__away = false;
await until(() => !$(".shell[data-state=restarting]") && !bar().dataset.state, "the Hub back");
return { waiting, late, back: seen() };
"""  # the top bar during the restart, after the restart's limit, and after the Hub is back

PASSWORD_ARM = """
const reply = (json) => () => ({ status: 200, json });
window.__fake["GET /setup/api/modules/preview"] = reply({ name: "enterprise", on: true, notes: [], needs: [], after: ["server", "enterprise"], refused: null });
window.__fake["POST /setup/api/modules"] = reply({ changed: true, modules: ["server", "enterprise"], notes: ["backups stop until a password is set"] });
let refusals = %REFUSALS%;
window.__fake["POST /setup/api/backups/list"] = () => (refusals-- > 0 ? { status: 503, json: { error: "ent_db_unavailable" } }
  : { json: { backups: [], keep_days: 30, password_set: false } });
"""  # Enterprise is turned on; the backup list is refused `%REFUSALS%` times before it answers

PASSWORD_DRIVE = """
location.hash = "#features";
await pageUp();
await unlockWithCode();
const row = await until(() => $('.coll--features [data-key="enterprise"]'), "the Enterprise row");
row.querySelector("button").click();
const drawer = await until(() => $("dialog[open].dialog--drawer"), "the drawer");
const apply = await until(() => { const b = btnIn(drawer, T("features_drawer_apply")); return b && b.getAttribute("aria-disabled") !== "true" ? b : null; }, "Apply");
apply.click();
await until(() => calls("backups/list").length, "the first read of the backup list");
const note = () => document.body.innerText.includes("backups stop until a password is set");
let told = false;
if (%LATE%) {
  const real = Date.now.bind(Date); Date.now = () => real() + 600000;      // the wait's limit has passed
  told = !!(await maybe(note, 80));
}
const ask = await maybe(() => $$("dialog[open]").find((d) => d.querySelector("input[name=backup_password]")), 120);
return { asked: !!ask, reads: calls("backups/list").length, told };
"""  # turns Enterprise on through the Features controls and waits for the question

APPLY_CLICK = """
location.hash = "#features";
await pageUp();
await unlockWithCode();
const row = await until(() => $('.coll--features [data-key="enterprise"]'), "the Enterprise row");
row.querySelector("button").click();
const drawer = await until(() => $("dialog[open].dialog--drawer"), "the drawer");
const apply = await until(() => { const b = btnIn(drawer, T("features_drawer_apply")); return b && b.getAttribute("aria-disabled") !== "true" ? b : null; }, "Apply");
"""  # opens the Enterprise drawer and waits for its Apply

OTHER_DIALOG_DRIVE = APPLY_CLICK + """
apply.click();
await until(() => calls("backups/list").length, "the first read of the backup list");
const other = document.body.appendChild(document.createElement("dialog"));
other.showModal();
const question = () => $$("dialog[open]").find((d) => d.querySelector("input[name=backup_password]"));
await until(() => calls("backups/list").length >= 2, "the read that is answered");
const over = !!(await maybe(question, 40));
other.close();
return { over, asked: !!(await maybe(question, 120)) };
"""  # another dialog is open when the Hub answers

SET_MEANWHILE_ARM = PASSWORD_ARM.replace("%REFUSALS%", "1") + """
window.__set = false;
const list = window.__fake["POST /setup/api/backups/list"];
window.__fake["POST /setup/api/backups/list"] = () => { const made = list(); if (window.__set) made.json.password_set = true; return made; };
"""  # the password can be set elsewhere while the question waits

LATE_RESTART_DRIVE = APPLY_CLICK + """
apply.click();
await until(() => calls("backups/list").length, "the first read of the backup list");
const real = Date.now.bind(Date); Date.now = () => real() + 600000;      // a long apply ...
document.dispatchEvent(new CustomEvent("sw:restart", { detail: false }));      // ... and only then the restart
const ask = await maybe(() => $$("dialog[open]").find((d) => d.querySelector("input[name=backup_password]")), 120);
return { asked: !!ask, reads: calls("backups/list").length };
"""  # the restart begins long after Apply

APPLY_ARM = PASSWORD_ARM.replace("%REFUSALS%", "1000") + """
window.__away = false;
window.__fake["GET /setup/api/state"] = () => (window.__away ? { reject: true } : null);
window.__fake["GET /setup/api/job"] = () => (window.__away ? { reject: true } : null);
"""  # the Hub refuses the connection from the moment Apply is pressed

APPLY_DRIVE = APPLY_CLICK + """
const states = [], bar = $(".topbar__hub");
let banner = false;
new MutationObserver((changes) => { for (const c of changes) for (const n of c.addedNodes) if (n.textContent.includes(T("common_banner_unreachable"))) banner = true; })
  .observe(document.body, { childList: true, subtree: true });
new MutationObserver(() => { if (bar.dataset.state) states.push(bar.dataset.state); }).observe(bar, { attributes: true, attributeFilter: ["data-state"] });
window.__away = true;
apply.click();
await until(() => $(".shell[data-state=restarting]") && bar.dataset.state === "restarting", "the restart");
return { states: [...new Set(states)], banner };
"""  # every state the top bar takes between Apply and the noticed restart, and whether the "cannot reach" banner came

BUTTON_ARM = """
const WORD = "0A1B2-C3D4E";
const log = "Nothing was changed. Not explained: not explained: events 3 to 4; 2026-01-01T00:00:00Z to 2026-01-02T00:00:00Z; link: events are missing --trail-word " + WORD;
window.__away = false;
window.__fake["GET /setup/api/apply"] = (call) => ({ json: { name: "apply", running: false, exit: 1, run: "r", next: log.length, text: call.url.endsWith("from=0") ? log : "" } });
window.__fake["POST /setup/api/apply"] = () => { window.__away = true; return { json: { ok: true, job_run: { name: "apply", run: "r2" } } }; };
window.__fake["GET /setup/api/state"] = () => (window.__away ? { reject: true } : null);
window.__fake["GET /setup/api/job"] = () => (window.__away ? { reject: true } : null);
"""  # a trail stop is shown; the Hub refuses the connection from the moment it has answered an apply

BUTTON_DRIVE = """
location.hash = "#features";
await pageUp();
await unlockWithCode();
const field = await until(() => $(".features__breaks input"), "the trail word field");
""" + APPLY_DRIVE[len(APPLY_CLICK):].replace("apply.click();", """if (%TRAIL%) { field.value = "0A1B2-C3D4E"; $(".features__breaks button").click(); }
else btnIn($(".features__apply"), T("features_apply_again")).click();""")  # the two apply buttons under the features

TABS_DRIVE = PROD_USER + """
await pageUp();
asUser({ "production.fleet.view": 1, "production.jobs.view": 1, "production.fleet.ready": 2 });
location.hash = "#production?view=tasks";
await until(() => $("[data-task-id]"), "the tasks view");
location.hash = "#production?view=queue";
await until(() => $("nav.subnav a[aria-current=page]"), "the queue view");
const links = $$("nav.subnav a");
const boxes = links.map((a) => a.getBoundingClientRect());
return { count: links.length, styled: links.every((a) => a.classList.contains("subnav__link")),
  padded: links.every((a) => parseFloat(getComputedStyle(a).paddingLeft) > 0),
  apart: boxes.every((b, i) => !i || b.top >= boxes[i - 1].bottom || b.left >= boxes[i - 1].right),
  wide: document.documentElement.scrollWidth - innerWidth, rows: new Set(boxes.map((b) => Math.round(b.top))).size,
  nav: getComputedStyle($("nav.subnav")).display + " " + getComputedStyle($("nav.subnav")).flexWrap,
  marked: links.filter((a) => getComputedStyle(a).boxShadow !== "none").map((a) => a.getAttribute("aria-current")) };
"""  # Production's tabs: class, padding, apart, overflow, how many rows, and which are drawn as the current one


@pytest.mark.parametrize("width", WIDTHS)
def test_a_restart_the_page_asked_for_is_not_a_hub_that_is_away(hub, tmp_path, width):
    out = drive(hub, tmp_path, f"w01_restart_{width}", RESTART_DRIVE, RESTART_ARM, width)
    assert out["waiting"]["state"] == "restarting" and T("restart_title") in out["waiting"]["text"], out
    assert T("topbar_hub_unreachable") not in out["waiting"]["text"], out
    assert out["late"]["state"] == "error" and T("topbar_hub_unreachable") in out["late"]["text"], out
    assert out["back"]["state"] is None and T("topbar_hub_unreachable") not in out["back"]["text"], out


@pytest.mark.parametrize("width", WIDTHS)
def test_the_backup_password_question_waits_for_the_hub(hub, tmp_path, width):
    arm = PASSWORD_ARM.replace("%REFUSALS%", "3")
    out = drive(hub, tmp_path, f"w01_password_{width}", PASSWORD_DRIVE.replace("%LATE%", "false"), arm, width)
    assert out["asked"] and out["reads"] >= 4, out


def test_a_hub_that_never_answers_ends_the_wait_and_keeps_the_note(hub, tmp_path):
    arm = PASSWORD_ARM.replace("%REFUSALS%", "1000")
    out = drive(hub, tmp_path, "w01_password_late", PASSWORD_DRIVE.replace("%LATE%", "true"), arm)
    assert not out["asked"] and out["told"] and out["reads"] == 2, out


def test_the_backup_password_question_waits_for_another_dialog(hub, tmp_path):
    arm = PASSWORD_ARM.replace("%REFUSALS%", "1")
    out = drive(hub, tmp_path, "w01_password_dialog", OTHER_DIALOG_DRIVE, arm)
    assert not out["over"] and out["asked"], out


def test_no_password_question_when_it_was_set_while_waiting(hub, tmp_path):
    script = OTHER_DIALOG_DRIVE.replace("other.close();", "window.__set = true;\nother.close();")
    out = drive(hub, tmp_path, "w01_password_meanwhile", script, SET_MEANWHILE_ARM)
    assert not out["over"] and not out["asked"], out


def test_the_backup_password_limit_counts_from_the_restart(hub, tmp_path):
    arm = PASSWORD_ARM.replace("%REFUSALS%", "3")
    out = drive(hub, tmp_path, "w01_password_restart", LATE_RESTART_DRIVE, arm)
    assert out["asked"] and out["reads"] >= 4, out


@pytest.mark.parametrize("width", WIDTHS)
def test_no_red_top_bar_before_the_restart_of_an_apply_is_noticed(hub, tmp_path, width):
    out = drive(hub, tmp_path, f"w01_apply_{width}", APPLY_DRIVE, APPLY_ARM, width)
    assert out["states"] == ["restarting"] and not out["banner"], out


@pytest.mark.parametrize("trail", ("false", "true"))
def test_no_red_top_bar_after_an_apply_button(hub, tmp_path, trail):
    out = drive(hub, tmp_path, f"w01_apply_button_{trail}", BUTTON_DRIVE.replace("%TRAIL%", trail), BUTTON_ARM)
    assert out["states"] == ["restarting"] and not out["banner"], out


@pytest.mark.parametrize("width", WIDTHS)
def test_the_production_tabs_have_their_spacing(hub, tmp_path, width):
    out = drive(hub, tmp_path, f"w01_tabs_{width}", TABS_DRIVE, PROD_ARM, width)
    assert out["count"] > 1 and out["styled"] and out["padded"] and out["apart"], out
    assert out["wide"] <= 0, out
    assert out["nav"] == "flex wrap" and out["marked"] == ["page"], out
    assert width < 1280 or out["rows"] == 1, out
