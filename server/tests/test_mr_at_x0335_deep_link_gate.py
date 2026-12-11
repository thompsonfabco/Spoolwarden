"""MR-AT-X0335: a deep link to an Overview place (#overview/storage-use) opens only after the Hub page has read its state
and the person is signed in, and a '?' tail on the address does not hide the place name (RTA-X0335). Real Hub page; the only
test control is timing: the page's first state answer is held back until the script lets it go."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# transport controls set before the page's own scripts (what the test Hub cannot do by itself)
ARM = 'window.__hold["GET /setup/api/state"] = [];'

# the page script: presses the page's controls and reads back what the page shows
DRIVE = """
await sleep(2000);
const out = { held: window.__hold["GET /setup/api/state"].length };      // the first state answer is out
out.dialog_while_state_held = !!$("dialog[open]");
out.place_reads_while_state_held = calls("/setup/api/storage-use").length;
const held = window.__hold["GET /setup/api/state"];
delete window.__hold["GET /setup/api/state"];
held.forEach((f) => f());
out.opened_after_state = !!(await maybe(() => $('dialog[open] [data-place="storage-use"]'), 80));
return out;
"""


def test_a_deep_link_waits_for_the_state(hub, tmp_path):
    out = drive(hub + "#overview/storage-use", tmp_path, "x0335_gate", DRIVE, ARM)
    assert out["held"] >= 1
    assert out["dialog_while_state_held"] is False, "the place opened before the page read its state"
    assert out["place_reads_while_state_held"] == 0
    assert out["opened_after_state"] is True


def test_a_deep_link_with_a_query_tail_still_opens_its_place(hub, tmp_path):
    out = drive(hub + "#overview/storage-use?from=alert", tmp_path, "x0335_query", DRIVE, ARM)
    assert out["opened_after_state"] is True, "the place name kept the ?tail and matched no place"


SIGN_IN_ARM = 'window.__patch["GET /setup/api/state"] = (j) => ({ ...j, enterprise: { ...(j.enterprise || {}), login_required: true } });'   # the Hub asks for a sign-in first

# the page script of the sign-in case
SIGN_IN_DRIVE = """
await pageUp();
await sleep(2500);
return { dialog: !!$("dialog[open]"), place_reads: calls("/setup/api/storage-use").length };
"""


def test_a_deep_link_waits_for_the_sign_in(hub, tmp_path):
    out = drive(hub + "#overview/storage-use", tmp_path, "x0335_signin", SIGN_IN_DRIVE, SIGN_IN_ARM)
    assert out["dialog"] is False, "the place opened over the sign-in"
    assert out["place_reads"] == 0
