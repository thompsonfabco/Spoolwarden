"""EA5: the shared alert banner, the Alerts list, the events poller and the browser-notification helper
(web-shared/alerts.js, alerts.css), pressed in a real headless browser through tests/page_drive.mjs and audited through
tests/aut5_run.mjs. The Hub is a stub: a fake GET api/events in the shape the Hub gives it, served by the page
(server/tests/alerts_ui/alerts-page.js); no server code is involved. The same skip rules as the page audit: no Node 22 or no
browser is a skip (a failure with AUT5_REQUIRED=1)."""
from __future__ import annotations

import functools
import http.server
import json
import os
import re
import subprocess
import threading
from pathlib import Path

import pytest

from test_hub_page_audit import _missing, _node

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "tests" / "page_drive.mjs"
RUNNER = ROOT / "tests" / "aut5_run.mjs"
DRIVE_JS = Path(__file__).with_name("alerts_ui") / "alerts-drive.js"
PAGE = "/server/tests/alerts_ui/page.html"
LOOKS = ["console", "workbench", "palette", "panes"]
WIDTHS = [1280, 1776, 1024, 768, 390]


class _Quiet(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript", ".css": "text/css",
                      ".svg": "image/svg+xml", ".json": "application/json", "": "application/octet-stream"}

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(ROOT)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _run(cmd: list[str], what: str):
    run = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=300)
    if run.returncode == 2 and "no Chrome, Edge or Chromium" in run.stderr:
        _missing(f"{what} needs a Chrome, Edge or Chromium (set AUT5_BROWSER)")
    if run.returncode == 3:
        _missing(f"{what}: " + run.stderr.strip().replace("AUT-5: ", "", 1))
    return run


def _drive(site: str, scenario: str, tmp_path: Path, page: str = "scenario=blank&manual=1", width: int = 1280, look: str = "console") -> dict:
    node = _node()
    if not node:
        _missing("the page driver needs Node 22 or later")
    script = tmp_path / f"{scenario}.js"
    script.write_text(DRIVE_JS.read_text(encoding="utf-8").replace("__SCENARIO__", scenario), encoding="utf-8")
    init = tmp_path / "init.js"
    init.write_text(f'try {{ localStorage.setItem("spoolwarden.look", "{look}"); }} catch (e) {{}}', encoding="utf-8")
    run = _run([node, str(DRIVER), "--url", site + PAGE + "?" + page, "--script", str(script), "--width", str(width), "--init", str(init)], "the page driver")
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout)


def test_banners_show_content_and_limits(site, tmp_path):
    out = _drive(site, "content", tmp_path, "scenario=layout")
    first = out["first"]
    # at most two, the most serious first, then the newest; a bad moment and a bad moment before the bad condition
    assert [b["title"] for b in first] == ["Print stopped on Study A1 mini", "Workshop X1 reports a problem"]
    assert [b["kind"] for b in first] == ["bad", "bad"]
    assert first[0]["text"].startswith("Print stopped on Study A1 mini gear.3mf stopped at 12 %. It was cancelled.")
    assert re.fullmatch(r"3 minutes ago · .+\d{2}:\d{2}", first[0]["time"])
    assert re.fullmatch(r"8 minutes ago · .+\d{2}:\d{2}", first[1]["time"])
    assert first[1]["text"].endswith(f"The nozzle temperature is abnormal and the printer stopped. {first[1]['time']}")
    assert all(b["action"] == "Open the printer" and b["href"] == "#printers" and b["dismiss"] for b in first)
    assert out["moreFirst"] == "3 more alerts"
    assert [b["role"] for b in first] == [None, None]          # present when the page opened: plain content
    assert out["toastsAtOpen"] == []                             # what was already there is history, not an arrival
    # dismissing one lets the next take its place
    assert out["afterDismiss"] == ["Workshop X1 reports a problem", "Storage on the Hub is full"] and out["moreAfter"] == "2 more alerts"
    assert out["hostKids"] == 3


def test_one_two_and_three_alerts(site, tmp_path):
    out = _drive(site, "limits", tmp_path)
    assert out["one"] == [1, None] and out["two"] == [2, None]
    assert out["three"] == [["Bench scale stopped answering", "Workshop X1 is paused"], "1 more alert"]     # the newest two
    assert out["threeText"][0].startswith("Bench scale stopped answering Last answer ") and out["threeText"][1].startswith("Workshop X1 is paused a.3mf is paused at 5 %.")


def test_dismiss_is_per_device_and_comes_back_if_worse_or_raised_again(site, tmp_path):
    out = _drive(site, "dismiss_rules", tmp_path)
    assert out["shown"] == [["Storage on the Hub is almost full", True]]
    assert out["afterDismiss"] == 0 and out["stored"] is not None            # kept in this browser's own storage
    assert out["stillHidden"] == 0 and out["stillHiddenLater"] == 0
    assert out["worse"] == [["bad", "Storage on the Hub is full"]]           # warn to bad: back
    assert out["afterSecond"] == 0
    assert out["cleared"] == 0 and out["keyAfterClear"] is None              # a cleared condition forgets the dismissal
    assert out["raisedAgain"] == ["Storage on the Hub is almost full"]       # raised again later: back


def test_conditions_clear_and_moments_stay_until_dismissed_for_24_hours(site, tmp_path):
    out = _drive(site, "conditions_and_moments", tmp_path)
    assert [t for t, _ in out["both"]] == ["Print stopped on Study A1 mini", "Filament ran out on Workshop X1"]   # bad before warn
    assert re.fullmatch(r"30 minutes ago · .+\d{2}:\d{2}", out["both"][0][1]) and out["both"][1][1].startswith("since ")
    assert out["condLeft"] == ["Print stopped on Study A1 mini"]             # the condition left by itself when it cleared
    assert out["at23h"] == 1 and out["at25h"] == 0                           # a moment lasts at most 24 hours
    assert out["errorShown"][0][0] == "Workshop X1 reports a problem" and "The chamber door is open." in out["errorShown"][0][1]
    assert out["errorStays"] == 1 and out["errorDismissed"] == 0 and out["errorKey"] == 1
    assert out["switchedOff"] == 0                                           # an alert type that is off shows no banner


def test_alerts_list_order_age_and_empty_text(site, tmp_path):
    out = _drive(site, "list", tmp_path, "scenario=layout")
    lay = out["layout"]
    assert lay["title"] == "Alerts" and lay["headings"] == ["Happening now", "Last 7 days"]
    titles = [r["title"] for r in lay["rows"]]
    # raised conditions first (bad, then warn newest first), then the events of the last 7 days, newest first, none older, none off
    assert titles == ["Storage on the Hub is full", "Running low: Polymaker PLA Teal", "Filament ran out on Workshop X1",
                      "Print stopped on Study A1 mini", "Workshop X1 reports a problem", "Print finished on Garage P1S"]
    assert lay["rows"][1]["text"] == "Spool 214 has 92 g left. 2 more in stock."
    assert lay["rows"][0]["text"] == "3.2 GB free of 64 GB. Backups and new photos may fail."
    assert [r["action"] for r in lay["rows"]] == ["Show storage use", "Show running low", "Open the printer", "Open the printer", "Open the printer", "Open the printer"]
    times = [r["time"] for r in lay["rows"]][3:]
    for got, expected_ago in zip(times, ["3 minutes ago", "8 minutes ago", "5 hours ago"]):
        assert re.fullmatch(rf"{re.escape(expected_ago)} · .+\d{{2}}:\d{{2}}", got)
    assert out["closed"] and out["focusBack"]
    assert out["empty"]["rows"] == [] and out["empty"]["empty"] == "No alerts in the last 7 days."


def test_poller_cursor_dedupe_rhythm_and_failure(site, tmp_path):
    out = _drive(site, "poller", tmp_path)
    cid = out["client"]
    assert cid and len(cid) >= 8                                             # the page's own id, kept in this browser
    assert out["firstUrl"].startswith("api/events?since_at=") and out["firstUrl"].endswith(f"&limit=200&alert=1&wait=0&client={cid}")   # first call: last 7 days by time
    assert out["secondUrl"] == f"api/events?since=0&alert=1&wait=0&client={cid}"
    assert out["thirdUrl"] == f"api/events?since=2&alert=1&wait=0&client={cid}" and out["cursor"] == 2
    assert out["stored"] == 2 and out["banners"] == 2 and out["toasts"] == 2   # polled three times, each event counted once
    assert out["timerPolls"] >= 3 and out["timerArrived"] == ["Workshop X1 reports a problem"]
    assert out["failedKept"] == 1 and out["recovered"] == 2
    assert out["stopped"] is True


def test_arrival_toast_once_per_alert(site, tmp_path):
    out = _drive(site, "arrivals", tmp_path)
    assert out["historyToasts"] == 0
    assert out["arrived"] == ["Print stopped on Study A1 mini"] and out["toastAction"] == "Show"
    assert out["raised"] == 2 and out["againWhileLasting"] == 2              # a condition: when raised, not again while it lasts
    assert out["clearedAndOff"] == 2                                          # clearing, or an alert type that is off: nothing
    assert out["raisedAfterClear"] == 3
    assert ["bad", "alert"] in out["roles"] or ["warn", "status"] in out["roles"]
    assert out["rolesLater"] == [None] * len(out["rolesLater"])


def test_gap_resyncs_and_test_alert_arrives_once(site, tmp_path):
    out = _drive(site, "gap_and_test", tmp_path)
    assert out["before"] == 1 and out["gapToasts"] == out["toastsBefore"] == 1 and out["afterGap"] == ["Print stopped on Workshop X1"]
    assert out["testToasts"] == ["Test alert"] and out["testOnce"] == 1


def test_a_restored_hub_with_lower_ids_resets_the_cursor(site, tmp_path):
    out = _drive(site, "hub_restored", tmp_path)
    assert out["before"] == 2 and out["cursorLower"] is True
    assert out["after"] == ["Storage on the Hub is almost full"]       # the old banners left; nothing was replayed as a toast
    assert out["toastsAfter"] == out["toastsBefore"]


def test_late_banners_are_announced_and_early_ones_are_plain(site, tmp_path):
    out = _drive(site, "late_roles", tmp_path, "scenario=blank")
    assert out["atOpen"] == []
    roles = {title: (kind, role) for title, kind, role in out["later"]}
    assert roles["Late one reports a problem"] == ("bad", "alert") and roles["Storage on the Hub is almost full"] == ("warn", "status")


def test_notification_helper_states_and_one_per_event(site, tmp_path):
    out = _drive(site, "notifications", tmp_path)
    assert out["real"] in ("default", "denied", "granted")
    assert out["initial"] == ["default", False, None]
    assert out["setOn"] == "granted" and out["asked"] == 1 and out["onAfter"] is True
    assert out["one"] == [["Print stopped on Study A1 mini", "gear.3mf stopped at 12 %. It was cancelled.", "sw-event-1"]]   # polled three times: one
    assert out["tags"][1] == "sw-condition-print-paused:p-3" and out["tags"][0].startswith("sw-event-")   # a condition by its key, a moment by its event
    assert out["afterClear"] == 2 and out["closedFlags"] == [False, True]    # clearing closes the condition's notification, sends none
    assert out["afterRaise"] == 2 and out["afterAgain"] == 2 and out["afterOff"] == 2                           # a condition once; an alert type off: none
    assert out["offState"] == [False, "granted"] and out["afterSwitchOff"] == 2
    perm, say, answer, on, asked = out["denied"]
    assert perm == "denied" and say["text"] == "Blocked in this browser's settings" and "site settings" in say["hint"]
    assert answer == "denied" and on is False and asked == 0 and out["deniedMade"] == 0
    perm, say, answer, on = out["unsupported"]
    assert perm == "unsupported" and say["text"] == "This browser cannot show notifications" and "public address" in say["hint"]
    assert answer == "unsupported" and on is False
    assert out["refused"][:2] == ["denied", False] and out["refused"][2]["text"] == "Blocked in this browser's settings"


def test_first_calls_page_through_a_full_week_without_replaying_it(site, tmp_path):
    out = _drive(site, "backfill", tmp_path)
    u = "api/events?since_at=T&limit=200&alert=1&wait=0"
    assert out["urls"] == [u, f"api/events?since={out['urls'][1].split('=')[1].split('&')[0]}&limit=200&alert=1&wait=0", out["urls"][2]]
    assert out["urls"][2].endswith("&limit=200&alert=1&wait=0") and out["urls"][2].startswith("api/events?since=")      # three answers: 200, 200, 50
    assert out["cursor"] == out["lastId"] and out["stored"] == 450
    assert out["toasts"] == 0 and out["notified"] == 0                       # none of the 450 backfilled events is an arrival
    assert len(out["banners"]) == 2 and out["more"] == "70 more alerts"      # the 72 moments under 24 h old, two shown
    assert out["rows"] == 450                                                # the Alerts list holds all of the week
    assert out["quiet"] == [0, 0, True]                                      # the next poll asks after the last id and brings nothing
    assert out["after"] == [1, ["Workshop X1 reports a problem"]]            # a genuinely new event does notify
    assert out["lateOld"] == [1, 1]                                          # an old event arriving late is history


def _audit(site: str, look: str, page: str, ready: str, widths=WIDTHS):
    node = _node()
    if not node:
        _missing("AUT-5 needs Node 22 or later")
    run = _run([node, str(RUNNER), "--url", site + PAGE + "?" + page, "--views", "#overview", "--widths", ",".join(map(str, widths)),
                "--look", look, "--ready", ready], "AUT-5")
    assert run.returncode == 0, run.stdout + run.stderr
    out = json.loads(run.stdout)
    assert out["failing"] == 0 and not out.get("allowed")
    for p in out["passes"]:          # each view really ran at its width
        assert (p["innerWidth"], p["dark"], p["coarse"]) == (p["width"], p["scheme"] == "dark", p["width"] <= 600), p
    assert {(p["width"], p["scheme"]) for p in out["passes"]} == {(w, s) for w in widths for s in ("light", "dark")}


# the page is set up and what the audit looks at is checked to be there (a throw fails the run): the banners and the "more" line, or the open list
READY_WAIT = "(async () => { for (let i = 0; i < 200 && !window.__ready; i++) await new Promise((r) => setTimeout(r, 50)); return window.__ready; })()"
READY_BANNERS = (READY_WAIT + ".then(() => new Promise((r) => setTimeout(r, 150))).then(() => { const n = document.querySelectorAll('.alert-host .banner').length, "
                 "m = document.querySelector('.alert-more'); if (n !== 2 || !m || m.textContent.trim() !== '3 more alerts') throw new Error('banners: ' + n); })")
READY_LIST = (READY_WAIT + ".then(() => { document.querySelector('.alert-more button').click(); return new Promise((r) => setTimeout(r, 300)); })"
              ".then(() => { const n = document.querySelectorAll('dialog[open] .alert-row').length; if (n !== 5) throw new Error('list rows: ' + n); })")


@pytest.mark.parametrize("look", LOOKS)
def test_banners_in_every_look_and_width(site, look):
    """Two banners and the "n more alerts" line: the page audit (names, roles, targets, no sideways scroll) at five widths, light and dark."""
    _audit(site, look, "scenario=layout", READY_BANNERS)


@pytest.mark.parametrize("look", LOOKS)
def test_alerts_list_in_every_look_and_width(site, look):
    _audit(site, look, "scenario=layout", READY_LIST)


def _notify_page(mode: str, tmp_path: Path, show: bool) -> dict:
    from spoolwarden import pairing
    node = _node()
    if not node:
        _missing("the notification check needs Node 22 or later")
    pairing.make_cert("localhost", ["127.0.0.1"], tmp_path / "cert")
    cmd = [node, str(Path(__file__).with_name("alerts_ui") / "https_notify.mjs"), "--cert", str(tmp_path / "cert" / "cert.pem"),
           "--key", str(tmp_path / "cert" / "key.pem"), "--mode", mode] + (["--show", "1"] if show else [])
    run = _run(cmd, "the notification check")
    assert run.returncode == 0, run.stdout + run.stderr
    out = json.loads(run.stdout)
    if mode == "interstitial":
        assert out["warning"] == "Privacy error"          # the certificate warning was there, and the page is behind it
    return out


@pytest.mark.parametrize("mode", ["interstitial", "flag"])
def test_assumption_1_notifications_on_the_hubs_self_signed_page(mode, tmp_path):
    """A page served with the Hub's own certificate, accepted through the browser's warning (or with
    its ignore flag), is a secure context and can create a notification once the permission is granted. Headless has no prompt:
    Browser.grantPermissions stands in for the person's "Allow" (alerts_ui/https_notify.mjs says what that does not prove).
    Required, whatever the OS: secure context, Notification present, permission "granted" after the grant, the Notification created
    without throwing and its show handler attached. Whether the OS then shows it is the opt-in test below."""
    out = _notify_page(mode, tmp_path, show=False)
    assert out["page"] == "hub | https" and out["secureContext"] is True and out["hasNotification"] is True
    assert out["permissionAtStart"] == "default" and out["grant"] == "ok"
    assert out["permissionAfterGrant"] == "granted" and out["created"] == "created" and out["wired"] is True


@pytest.mark.parametrize("mode", ["interstitial", "flag"])
def test_assumption_1_show_event_opt_in(mode, tmp_path):
    """Opt-in proof that the browser also fires "show" (the OS displays the toast): AUT5_NOTIFY_SHOW=1. Not a gate: Windows
    notification or focus settings can keep a toast from showing, which says nothing about the code."""
    if os.environ.get("AUT5_NOTIFY_SHOW") != "1":
        pytest.skip("opt-in: set AUT5_NOTIFY_SHOW=1 to also require the browser's \"show\" event (needs the OS to display notifications)")
    out = _notify_page(mode, tmp_path, show=True)
    assert out["created"] == "created" and out["shown"] == "show"


def test_poll_while_in_flight_coalesces_to_one_extra_poll(tmp_path):
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("needs node")
    probe = tmp_path / "poll_probe.mjs"
    probe.write_text(
        f"""
import {{ readFileSync }} from "node:fs";
import vm from "node:vm";
const host = {{ replaceChildren() {{}} }};
const ctx = {{
  window: {{}},
  document: {{ addEventListener() {{}}, visibilityState: "visible" }},
  localStorage: {{ getItem() {{ return "c1"; }}, setItem() {{}} }},
  SW: {{ h: () => ({{}}), t: (k) => k }},
  ALERTS_DEFAULT_LIMIT: 200, ALERTS_PAINT_INTERVAL_MS: 30000, ALERTS_POLL_INTERVAL_MS: 10000, ALERTS_ROLE_CLEAR_MS: 4000, ALERTS_SKEW_MS: 600000, DAY_MS: 86400000, WEEK_MS: 604800000,
  api: () => Promise.resolve({{}}), ask: () => Promise.resolve(false), banner: () => ({{}}), btn: () => ({{}}), h: () => ({{}}), icon: () => ({{}}), openModal: () => ({{}}), t: (k) => k, toast: () => {{}},
  setTimeout, clearTimeout, setInterval, clearInterval, URL, URLSearchParams, Date, Map, Set, Object, Promise, Error,
}};
ctx.window = ctx;
const alertsSrc = readFileSync({str((Path(__file__).resolve().parents[2] / "web-shared" / "alerts.js"))!r}, "utf8")
  .replace(/^\\s*import\\s+[\\s\\S]*?from\\s+["'][^"']+["'];\\s*/gm, "")
  .replace(/^\\s*export\\s+default\\s+[^;]+;\\s*/gm, "")
  .replace(/^\\s*export\\s+(?=(?:const|let|var|function|async\\s+function|class)\\b)/gm, "");
vm.runInNewContext(alertsSrc, ctx);
let calls = 0, release;
ctx.SW_ALERTS.start({{
  host,
  interval: 60000,
  api: () => {{
    calls += 1;
    if (calls === 1) return new Promise((r) => {{ release = r; }});
    return Promise.resolve({{ events: [], next: 10 }});
  }},
}});
await Promise.resolve();
ctx.SW_ALERTS.poll();
ctx.SW_ALERTS.poll();
ctx.SW_ALERTS.poll();
release({{ events: [], next: 9 }});
for (let i = 0; i < 10; i++) await Promise.resolve();
ctx.SW_ALERTS.stop();
console.log(JSON.stringify({{ calls }}));
""",
        encoding="utf-8",
    )
    r = subprocess.run([node, str(probe)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout.strip()) == {"calls": 2}



def test_quiet_hours_and_condition_actions_in_browser(site, tmp_path):
    out = _drive(site, "delivery_policy", tmp_path)
    assert (out["quiet"], out["active"], out["repeated"], out["escalated"]) == (0, 1, 0, 1)
    assert (out["muted"], out["restored"]) == (0, 1)
    assert out["summary"] == out["final"] == ["Alerts during quiet hours: 1"]


def test_account_switch_preserves_own_dismissals_and_discards_disabled_digest(site, tmp_path):
    out = _drive(site, "delivery_accounts", tmp_path)
    assert out == {"quiet": 0, "otherVisible": 1, "otherToasts": 1,
                   "returned": [0, 0], "staleDigest": 0}
