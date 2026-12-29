"""The messages of the Updates section do not lie over its buttons (D1117)."""
import pytest

from spoolwarden import updates

from test_hub_device_tab import DEVICES_PRELUDE, _drive
from test_hub_page_audit import UPDATES, hub_app, hub_change  # noqa: F401
from test_setup_page import env, helper, manager  # noqa: F401

# page steps: stacked failure toasts over the Update button
SCRIPT = DEVICES_PRELUDE + """
location.hash = "#updates";
await until(() => $(".page-head__actions .btn--primary"), "the Update button");
for (let i = 0; i < 2; i++) window.SW.toast("Installing 0.5.3 failed before. ".repeat(4), "bad");
await sleep(600);
out.covered = $$(".page-head__actions .btn").filter((b) => {
  const r = b.getBoundingClientRect(), hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  return !!hit?.closest(".toast");
}).map(text);
out.buttons = $$(".page-head__actions .btn").map(text);
out.toasts = $$(".toast").length;
return out;
"""


@pytest.mark.browser_audit
@pytest.mark.parametrize("width", [390, 1400])
def test_a_message_leaves_the_update_buttons_free(hub_change, tmp_path, monkeypatch, width):
    data = {**UPDATES, "newer": True, "latest": "0.5.3", "update_refused": None}
    monkeypatch.setattr(updates, "view", lambda cfg: data)
    page = _drive(hub_change + "#updates", tmp_path, SCRIPT, width, "light")
    assert len(page["buttons"]) == 2 and page["toasts"] == 2, page
    assert page["covered"] == [], page
