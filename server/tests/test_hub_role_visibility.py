"""X0346. Exercise the real Hub editor with filtered Enterprise responses at the transport boundary."""
from __future__ import annotations

import json

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive


# page script: fakes an Enterprise Hub with one role; __SECTIONS__ is what the role editor may show
ARM = """
window.__patch["GET /setup/api/state"] = (j) => ({
  ...j, modules: [...(j.modules || []).filter(m => m.name !== "enterprise"), { name: "enterprise", on: true }]
});
window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];
window.__fake["GET /setup/api/enterprise/users"] = () => ({ json: { users: [] } });
window.__fake["GET /setup/api/enterprise/service-accounts"] = () => ({ json: { service_accounts: [] } });
window.__fake["GET /setup/api/enterprise/roles"] = () => ({ json: {
  sections: __SECTIONS__,
  roles: [{ id: "crew", name: "Crew", sections: { printers: 0, production: 0 },
            functions: { "production.jobs.view": 1, "production.gateway.manage": 2, "production.rules.publish": 0 } }]
} });
window.__fake["POST /setup/api/enterprise/roles"] = () => ({ json: { ok: true } });
"""

# page script: changes one grant of that role, saves, and returns what was shown and sent
EDIT = """
location.hash = "#enterprise/users";
await pageUp();
await unlockWithCode();
const card = await until(() => $(".ent__role-card"), "the Crew role");
const rows = $$(".ent__func-name", card).map(el => el.textContent);
const sections = $$(".ent__section", card).length;
$('input[name="fn-crew-printers-printers.manage"][value="RO"]', card).click();
btnIn(card, T("ent_role_save")).click();
const post = await until(() => calls("POST /setup/api/enterprise/roles")[0], "the role save");
const { id, functions } = JSON.parse(post.body);
return { rows, sections, id, functions };
"""


@pytest.mark.parametrize("partial", [None, [], {}, ["production.jobs.view"]], ids=["off", "empty", "missing", "jobs"])
def test_role_editor_preserves_hidden_grants(hub, tmp_path, partial):
    sections = {"printers": ["printers.manage"]}
    if partial is not None:
        sections["production"] = partial
    out = drive(hub, tmp_path, "role_visibility", EDIT, ARM.replace("__SECTIONS__", json.dumps(sections)))
    assert out["sections"] == 1 + bool(partial)
    assert sorted(out["rows"]) == sorted(fn for group in sections.values() for fn in group)
    assert out["id"] == "crew"
    assert out["functions"]["printers.manage"] == "RO"
    assert out["functions"]["production.jobs.view"] == "RO"
    assert out["functions"]["production.gateway.manage"] == "RW"
    assert out["functions"]["production.rules.publish"] == "NA"
