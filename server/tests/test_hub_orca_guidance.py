"""X0074. The public Presets card explains a missing Orca request only when advised."""

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# Seed a successful zero build with separate diagnostic messages.
ARM = """
window.__patch["GET /setup/api/presets"] = (j) => {
  const v = { ...j, build: { stamp: "build-74", problems: 1 }, presets: 0,
              problems: ["Invalid preset configuration"], waiting_text: "Waiting for upload" };
  delete v.orca_presets;
  delete v.orca_guidance;
  if (%GUIDANCE%) v.orca_guidance = true;
  return v;
};
"""

# Read the rendered card and its independent build summary.
DRIVE = """
location.hash = "#presets";
await pageUp();
await until(() => $("main .card .problems"), "the build diagnostics");
const card = $("main .card .problems").closest(".card");
return { text: card.innerText, meta: $(".page-head__meta .mono").innerText };
"""


@pytest.mark.parametrize("guidance", [True, False], ids=["guidance", "absent"])
def test_orca_guidance_preserves_build_diagnostics(hub, tmp_path, guidance):
    arm = ARM.replace("%GUIDANCE%", "true" if guidance else "false")
    out = drive(hub, tmp_path, "orca_guidance", DRIVE, arm)
    text = out["text"]
    assert T("presets_build_summary_plain", stamp="build-74", presets=0, count=1) in text
    assert out["meta"] == T("presets_meta_build_plain", stamp="build-74", count=0)
    assert "Invalid preset configuration" in text
    assert "Waiting for upload" in text
    if guidance:
        for term in ("slicer_printers", "exact orca printer name", "nozzle", "rebuild", "sync"):
            assert term in text.lower(), text
    else:
        assert "slicer_printers" not in text
