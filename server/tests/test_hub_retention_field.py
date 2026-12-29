"""The SIEM card says how long audit records may be kept and since when a longer time counts, and sends the number the
person typed (F104). Real Hub page; the Enterprise routes, whose real answers need PostgreSQL, are answered here."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from test_mr_at_w4l_x0009_policy_version import ARM
from w2c01_lib import drive

# the page script: opens the SIEM card on the Activity tab, types 1000 days and saves
PAGE = """
location.hash = "#enterprise/overview";
await pageUp();
await unlockWithCode();
const tab = (v) => { const r = $("input[name=ent-subtab][value=" + v + "]"); r.click(); r.dispatchEvent(new Event("change", { bubbles: true })); };
await until(() => $("input[name=ent-subtab][value=activity]"), "the tabs");
tab("activity");
const card = await until(() => $$("section.card").find((s) => s.querySelector("input[name=retention_days]")), "the SIEM card");
card.querySelector("input[name=retention_days]").value = "1000";
btnIn(card, T("common_save_changes")).click();
await until(() => calls("enterprise/siem").some((c) => c.key === "POST /setup/api/enterprise/siem"), "the SIEM save");
return { text: card.innerText, sent: calls("enterprise/siem").filter((c) => c.key === "POST /setup/api/enterprise/siem").map((c) => JSON.parse(c.body)) };
"""


def test_the_card_says_the_limit_and_sends_a_longer_retention(hub, tmp_path):
    arm = ARM.replace("%V1%", "7").replace("%V2%", "8").replace("%SAVE%", "ok").replace("%R%", "8")
    out = drive(hub + "#enterprise/overview", tmp_path, "f104retention", PAGE, arm)
    assert [s.get("retention_days") for s in out["sent"]] == [1000]
    assert T("ent_siem_retention_days") in out["text"] and "365" in T("ent_siem_retention_days")
    assert T("ent_siem_retention_hint") in out["text"]
