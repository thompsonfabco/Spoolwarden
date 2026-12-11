"""MR-AT-X0383: the Operations diagnostics panel reads the Enterprise database size with the setup code, as the other
Enterprise reads do, and says so when that read fails (RTA-X0383). Real Hub page and routes. Transport controls: the state
answer says Enterprise is on, and the capacity route (whose real answer needs PostgreSQL) answers by the rule the real
route has (the code header is required), or fails."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport control: the state answer lists the Enterprise module as on
ENTERPRISE_ON = ('window.__patch["GET /setup/api/state"] = (j) => ({ ...j, modules: [...(j.modules || []).filter((m) => m.name !== "enterprise"), { name: "enterprise", on: true }] });\n'
                 'window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];\n')

# transport controls: Enterprise on, and a capacity route that wants the setup code header
NEEDS_CODE = ENTERPRISE_ON + """window.__fake["GET /setup/api/operations/enterprise-capacity"] = (c) => (c.headers["X-Setup-Code"]
  ? { json: { samples: [{ at: 1, pg_bytes: 4096, pg_free: 1000 }], forecast: null } } : { status: 403, json: { error: "the setup code is needed" } });
"""

# transport controls: Enterprise on, and a capacity route that fails
FAILS = ENTERPRISE_ON + 'window.__fake["GET /setup/api/operations/enterprise-capacity"] = () => ({ status: 500, json: { error: "capacity boom" } });\n'

# the page script: presses the page's controls and reads back what the page shows
DRIVE = """
await pageUp();
await unlockWithCode();
await until(() => typeof S !== "undefined" && S.modules.some((m) => m.name === "enterprise" && m.on), "the state with Enterprise on");
const panel = $$("details.overview__guide").find((d) => d.querySelector("summary")?.textContent.trim() === T("ops_title"));
panel.open = true;
await sleep(3000);
return { text: panel.textContent, asked: calls("operations/enterprise-capacity").length };
"""


def test_the_capacity_read_carries_the_code_and_shows_the_database_line(hub, tmp_path):
    out = drive(hub, tmp_path, "x0383_code", DRIVE, NEEDS_CODE)
    assert out["asked"] >= 1
    assert "PostgreSQL" in out["text"], "the capacity read went without the setup code and its failure was dropped"


def test_a_failed_capacity_read_is_said(hub, tmp_path):
    out = drive(hub, tmp_path, "x0383_fail", DRIVE, FAILS)
    assert "apacity boom" in out["text"], "the failed Enterprise capacity read was dropped without a message"
