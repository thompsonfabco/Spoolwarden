"""MR-AT-X0059 / X0154: the Enterprise page shows words, not a raw key or a code, when the Enterprise database is not up
(RTA-X0059, RTA-X0154). Real Hub page. Transport controls: the state answer says Enterprise is on, and the overview route
(whose real answer needs PostgreSQL) answers with the 503 the real Hub sends when its database is down."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport control: the state answer lists the Enterprise module as on
ENTERPRISE_ON = ('window.__patch["GET /setup/api/state"] = (j) => ({ ...j, modules: [...(j.modules || []).filter((m) => m.name !== "enterprise"), { name: "enterprise", on: true }] });\n'
                 'window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];\n')

# transport control: the 503 of a Hub whose Enterprise database is down (middleware.py: error is the code, message the words)
DB_DOWN = ENTERPRISE_ON + """window.__fake["GET /setup/api/enterprise/overview"] = () => ({ status: 503, json: {
  error: "ent_db_unavailable", code: "ent_db_unavailable", message: "Enterprise database is unavailable. Sign-in and changes are paused until it returns." } });
"""

# the page script: the Enterprise section after the failed overview read
DRIVE = """
location.hash = "#enterprise";
await pageUp();
await until(() => $('[data-section="enterprise"]'), "the Enterprise section");
await until(() => $('[data-section="enterprise"] .state, [data-section="enterprise"] [role="alert"]') || /unavailable/i.test($('[data-section="enterprise"]').textContent), "the failed read said");
await sleep(500);
return { text: $('[data-section="enterprise"]').textContent };
"""


def test_a_down_enterprise_database_is_said_in_words(hub, tmp_path):
    out = drive(hub, tmp_path, "x0059", DRIVE, DB_DOWN)
    assert "enterprise_error" not in out["text"], "the heading is the raw catalogue key"
    assert "Ent_db_unavailable" not in out["text"], "the reason is the raw error code"
    assert T("enterprise_error", reason="").strip() in out["text"]
    assert "Enterprise database is unavailable" in out["text"]
