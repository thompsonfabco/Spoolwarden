"""MR-AT-X0381: when the plugin manifest cannot be read, the page says so instead of silently leaving the plugin tabs out
(RTA-X0381). Real Hub page. Transport control: the manifest route answers with an HTTP 500 (this Hub does not fail on its
own)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport control: the failing manifest read
ARM = 'window.__fake["GET /setup/api/plugins/manifest"] = () => ({ status: 500, json: { error: "manifest boom" } });\n'

# the page script: what the page's notices say once it is up
DRIVE = """
await pageUp();
await until(() => $(".toast"), "a notice");
return { text: $$(".toast").map((t) => t.textContent).join(" | ") };
"""


def test_a_failed_plugin_manifest_is_said(hub, tmp_path):
    out = drive(hub, tmp_path, "x0381", DRIVE, ARM)
    assert "anifest boom" in out["text"], "the failed manifest read was dropped without a message"
    assert T("plugins_unread", reason="").strip() in out["text"]
