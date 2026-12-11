"""MR-AT w3 group B: a Hub with the reader module off is not asked for the label reader's corrections, which it refuses with a 409
(RTA-X0239). Real Hub page; the one test control is a field of the real settings answer (the reader module switched off)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive

# the page script of the label reader group with the reader module off
READER_DRIVE = """
location.hash = "#settings/label-reader";
await pageUp();
await until(() => $("#set-label-reader"), "the label reader group");
await sleep(2000);
return { reads: calls("label-reader/corrections").length };
"""

# the real settings answer with the reader module off
READER_ARM = 'window.__patch["GET /setup/api/settings/general"] = (j) => ({ ...j, local_intake_on: false });'


def test_a_hub_with_the_reader_off_is_not_asked_for_corrections(hub, tmp_path):
    out = drive(hub, tmp_path, "w3b_reader", READER_DRIVE, READER_ARM)
    assert out["reads"] == 0, "Settings asked for the label reader's corrections and got a 409"
