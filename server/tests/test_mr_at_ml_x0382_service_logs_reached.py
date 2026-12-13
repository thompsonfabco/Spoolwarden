"""MR-AT-X0382: the service-log viewer of the Hub page can be reached (RTA-X0382: "the service-log viewer (logs,
logs/units) cannot be reached"). Mounted run: the real Hub page app with its real routes and its in-process helper
(no systemd on the test Hub, so a log reads as empty); nothing on the transport is faked. The page is opened at its
start, Logs is chosen from its own navigation, Service logs from the segment when Activity history is on, the page is
unlocked with the code and Show is pressed."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# the page script: from the start page to a read service log, through the page's own controls
DRIVE = """
await pageUp();
const nav = await until(() => $$('a[href="#logs"]').find((a) => a.offsetParent !== null), "a visible Logs link");
nav.click();
await until(() => location.hash.startsWith("#logs") && $("main .card"), "the Logs page");
const seg = await maybe(() => $('input[name="logs-view"][value="service"]'), 30);
if (seg) { seg.click(); seg.dispatchEvent(new Event("change", { bubbles: true })); }
const select = await until(() => $$('.logs__controls select').find((s) => [...s.options].some((o) => o.value.endsWith(".service"))), "the service list");
const units = [...select.options].map((o) => o.value);
await unlockWithCode();
const show = await until(() => $$("button", select.closest(".logs__controls")).find((b) => !b.disabled), "the Show button");
show.click();
const block = await until(() => $(".logs__out .code"), "the log block");
return { units, segment: !!seg, read: calls("/setup/api/logs").filter((c) => !c.key.includes("units")).length,
         caption: block.querySelector(".code__caption").textContent, text: block.querySelector("pre").textContent };
"""


def test_the_service_logs_are_reached_from_the_page_and_read(hub, tmp_path):
    out = drive(hub, tmp_path, "mlx0382", DRIVE)
    assert out["units"], "the Hub listed no service for the features that are on"
    assert out["read"] == 1, "Show did not ask the Hub for the log"
    assert out["caption"] == out["units"][0]
    assert out["text"] == T("logs_empty"), "the empty log of a Hub without systemd"
