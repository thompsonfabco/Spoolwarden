"""MR-AT-X0001: Enterprise switched off or never provisioned. The Hub page shows the switched-off view, not a panel that
reads enterprise/* routes and fails with a 503 (RTA-X0001). Real Hub page and routes; no transport control is armed."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# the page script: presses the page's controls and reads back what the page shows
DRIVE = """
location.hash = "#enterprise";
await pageUp();
await until(() => $('[data-section="enterprise"]'), "the Enterprise section");
await sleep(2500);
return {
  enterprise_reads: calls("/setup/api/enterprise/").map((c) => c.key),
  titles: $$("main h2, main .empty__title").map((e) => e.textContent.trim()),
  nav_off: $('nav a[href="#enterprise"]').dataset.state || null,
};
"""


def test_the_enterprise_section_of_a_hub_without_enterprise_says_it_is_off(hub, tmp_path):
    out = drive(hub, tmp_path, "x0001", DRIVE)
    assert out["nav_off"] == "off"
    assert out["enterprise_reads"] == [], "the Enterprise section read enterprise/* routes on a Hub where Enterprise is off"
    assert out["titles"] == [T("enterprise_off_title")]
