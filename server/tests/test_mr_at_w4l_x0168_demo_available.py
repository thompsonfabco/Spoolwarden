"""MR-AT-W4L-X0168: "Try the demo" is offered only where the Hub says a demo can start: the setup state's `demo_available`
(lane srv-a). With `false`, or with no flag (the contract: a missing key means false), the Getting started card, its
first-run sample option and Settings > General offer no demo; with `true` they do, and pressing it calls the route lane srv-a's contract
names (`POST /setup/api/demo`, `on: true`) (RTA-X0168). Real Hub page. Transport controls: the state answer's
`demo_available`, and the demo route answering as a mounted one would."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w3c01c_lib import drive

# transport control: the state answer with `demo_available` set to %FLAG% (`null` leaves the key out) and no demo running
ARM = """
const flag = %FLAG%;
window.__patch["GET /setup/api/state"] = (j) => { const { demo_available, ...rest } = j; return { ...rest, demo: false, ...(flag === null ? {} : { demo_available: flag }) }; };
window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];
window.__fake["POST /setup/api/demo"] = () => ({ json: { ok: true, demo: true } });
"""

# the page script: reads the Getting started card on Overview, then Settings > General, for a demo button, and presses
# Settings > General's one when it is there
DRIVE = """
location.hash = "#overview";
await pageUp();
await unlockWithCode();
const show = $('[data-action="start-show"]');
if (show) show.click();
await until(() => $(".start"), "the Getting started card");
await sleep(500);
const start = !!$('[data-action="start-demo"], [data-action="first-run-sample"]');
location.hash = "#settings/general";
await until(() => $('.settings__group[data-id="general"]'), "Settings > General");
await sleep(800);
const settings = $('[data-action="settings-try-demo"]');
if (!settings) return { start, settings: false };
settings.click();
await until(() => calls("/setup/api/demo").length, "the demo request");
const c = calls("/setup/api/demo")[0];
return { start, settings: true, route: c.key, on: JSON.parse(c.body).on };
"""


def _run(hub, tmp_path, name, flag):
    return drive(hub, tmp_path, name, DRIVE, ARM.replace("%FLAG%", flag))


def test_no_demo_is_offered_when_the_hub_says_none_can_start(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0168off", "false")
    assert out == {"start": False, "settings": False}, out


def test_no_demo_is_offered_when_the_state_has_no_flag(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0168none", "null")
    assert out == {"start": False, "settings": False}, out


def test_the_demo_is_offered_when_available(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0168on", "true")
    assert out == {"start": True, "settings": True, "route": "POST /setup/api/demo", "on": True}, out
