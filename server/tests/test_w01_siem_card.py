"""The SIEM card sends only what was changed in it, with the policy version it was opened with, and says so when the save
is refused as old or the Hub is busy (F121). Real Hub page, the Enterprise routes answered as the Hub answers them."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from test_mr_at_w4l_x0009_policy_version import ARM
from w2c01_lib import drive

# the SIEM routes: the card as read, and the answer of its save
SIEM = """
window.__fake["GET /setup/api/enterprise/siem"] = () => ({ json: { policy_version: 7, siem: { syslog_host: "log.example.test", syslog_port: 6514, format: "json", retention_days: 1000 } } });
window.__fake["POST /setup/api/enterprise/siem"] = () => (%REPLY%);
"""

# opens the card, changes the port only, saves, and reads back what was sent and shown
DRIVE = """
location.hash = "#enterprise/activity";
await pageUp();
await unlockWithCode();
const card = () => $$("section.card").find((s) => s.querySelector("input[name=syslog_host]"));
await until(card, "the SIEM card");
await sleep(500);
const reads = calls("enterprise/siem").filter((c) => c.key === "GET /setup/api/enterprise/siem").length;
const port = card().querySelector("input[name=syslog_port]");
port.value = "1514";
port.dispatchEvent(new Event("input", { bubbles: true }));
btnIn(card(), T("common_save_changes")).click();
await until(() => calls("enterprise/siem").some((c) => c.key === "POST /setup/api/enterprise/siem"), "the SIEM save");
await sleep(1500);
return { saves: calls("enterprise/siem").filter((c) => c.key === "POST /setup/api/enterprise/siem").map((c) => JSON.parse(c.body)),
  reads: calls("enterprise/siem").filter((c) => c.key === "GET /setup/api/enterprise/siem").length - reads, text: document.body.innerText };
"""


def _run(hub, tmp_path, name, reply):
    arm = ARM.replace("%V1%", "7").replace("%V2%", "8").replace("%SAVE%", "ok").replace("%R%", "9")
    return drive(hub + "#enterprise/activity", tmp_path, name, DRIVE, arm + SIEM.replace("%REPLY%", reply))


def test_only_the_changed_field_is_saved_with_the_version(hub, tmp_path):
    out = _run(hub, tmp_path, "w01siemsave", "{ json: { ok: true } }")
    assert [{k: v for k, v in s.items() if k != "code"} for s in out["saves"]] == [{"syslog_port": 1514, "policy_version": 7}], out["saves"]
    assert out["reads"] >= 1, "the card was not read again after its save"


def test_a_save_from_an_old_card_reads_it_again_and_says_why(hub, tmp_path):
    out = _run(hub, tmp_path, "w01siemstale", '{ status: 409, json: { error: "changed", code: "policy_changed" } }')
    assert out["reads"] >= 1, "the card was not read again"
    assert T("ent_policy_changed") in out["text"], out["text"][-400:]


def test_a_busy_hub_is_said_in_the_pages_words(hub, tmp_path):
    out = _run(hub, tmp_path, "w01siembusy", '{ status: 503, json: { error: "another process holds /etc/x (fuser -v)", code: "settings_busy" } }')
    assert T("hub_settings_busy") in out["text"] and "fuser" not in out["text"], out["text"][-400:]
