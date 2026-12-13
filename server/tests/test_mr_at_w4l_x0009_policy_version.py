"""MR-AT-W4L-X0009: the Enterprise policy form sends back the policy version it was opened with, and when the Hub answers
409 `policy_changed` (another save came first) the page reads the overview again, shows the policy as it is now and says so,
and never saves over it (RTA-X0009; contract in lane srv-a's report: `policy_version` in GET enterprise/overview, in the
toggles save and in its reply). After its own save the page keeps the version that save stored, and when the overview read
after it shows another version (someone saved in between) it shows the policy as it is now and says so, never pairing a newer
version with older form values; a failed read keeps the stored version. A SIEM save in between is followed by a fresh read.
A Hub that sends no version is saved as before. Real Hub page. Transport controls: Enterprise on in the state answer, and
the Enterprise routes (whose real answers need PostgreSQL) answered as the contract says."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls: Enterprise on; the overview answers with version %V1% until a save was sent and %V2% (and 12 sessions a
# user) after it ("fail": answers 500; the page reads the overview more than once on opening); the toggles save answers %SAVE%
# ("stale": 409 policy_changed, "ok": saved, its reply naming version %R%)
ARM = """
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, modules: [...(j.modules || []).filter((m) => m.name !== "enterprise"), { name: "enterprise", on: true }] });
window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];
let posted = false;
const overview = (version, sessions) => ({ toggles: {}, policy: { sessions: { client_abs_s: 7776000, max_sessions_per_user: sessions }, password: {}, devices: {}, webauthn: {} },
  rbac: { builtin_roles: { administrator: {}, sync: {} } }, ...(version === null ? {} : { policy_version: version }) });
const v2 = %V2%;
window.__fake["GET /setup/api/enterprise/overview"] = () => (!posted ? { json: overview(%V1%, 10) }
  : v2 === "fail" ? { status: 500, json: { error: "the store could not be read" } } : { json: overview(v2, 12) });
window.__fake["POST /setup/api/enterprise/toggles"] = () => (posted = true, "%SAVE%" === "stale"
  ? { status: 409, json: { error: "The Enterprise policy was changed since this form was opened. Reload it and make your change again; nothing was saved.", code: "policy_changed", field: "policy_version" } }
  : { json: { ok: true, ...(%R% === null ? {} : { policy_version: %R% }) } });
window.__fake["GET /setup/api/enterprise/activity"] = () => ({ json: { events: [] } });
window.__fake["GET /setup/api/enterprise/siem"] = () => ({ json: { siem: { syslog_host: "", syslog_port: 6514, format: "json", retention_days: 0 } } });
window.__fake["POST /setup/api/enterprise/siem"] = () => { posted = true; return { json: { ok: true } }; };   // the SIEM save stores policy too
"""

# the page script: opens the overview, presses the policy card's Save %PRESSES% times, and reads back the saves, the reads,
# the sessions field and the card's text
DRIVE = """
location.hash = "#enterprise/overview";
await pageUp();
await unlockWithCode();
const card = () => $$("section.card").find((s) => s.querySelector("h2")?.textContent.trim() === T("ent_policy_title") && s.querySelector("input[name=max_sessions_per_user]"));
await until(card, "the policy card");
await sleep(300);
let readsAtSave = calls("enterprise/overview").length;
for (let i = 0; i < %PRESSES%; i++) {
  const before = calls("enterprise/toggles").length;
  btnIn(card(), T("common_save_changes")).click();
  await until(() => calls("enterprise/toggles").length > before, "the save");
  await sleep(1500);
}
return { saves: calls("enterprise/toggles").filter((c) => c.key === "POST /setup/api/enterprise/toggles").map((c) => JSON.parse(c.body)),
  reads: calls("enterprise/overview").length - readsAtSave, sessions: card().querySelector("input[name=max_sessions_per_user]").value, text: card().innerText };
"""

# the page script: opens the overview, saves the SIEM settings on the Activity tab, comes back and saves the policy form
VIA_SIEM = """
location.hash = "#enterprise/overview";
await pageUp();
await unlockWithCode();
const card = () => $$("section.card").find((s) => s.querySelector("h2")?.textContent.trim() === T("ent_policy_title") && s.querySelector("input[name=max_sessions_per_user]"));
await until(card, "the policy card");
const tab = (v) => { const r = $("input[name=ent-subtab][value=" + v + "]"); r.click(); r.dispatchEvent(new Event("change", { bubbles: true })); };
tab("activity");
const siemCard = await until(() => $$("section.card").find((s) => s.querySelector("input[name=syslog_host]")), "the SIEM card");
btnIn(siemCard, T("common_save_changes")).click();
await until(() => calls("enterprise/siem").some((c) => c.key === "POST /setup/api/enterprise/siem"), "the SIEM save");
await sleep(800);
tab("overview");
await until(card, "the policy card again");
await sleep(500);
btnIn(card(), T("common_save_changes")).click();
await until(() => calls("enterprise/toggles").length, "the policy save");
return { saves: calls("enterprise/toggles").filter((c) => c.key === "POST /setup/api/enterprise/toggles").map((c) => JSON.parse(c.body)) };
"""


def _run(hub, tmp_path, name, v1, v2, save, presses, r="9"):
    arm = ARM.replace("%V1%", v1).replace("%V2%", v2).replace("%SAVE%", save).replace("%R%", r)
    return drive(hub + "#enterprise/overview", tmp_path, name, DRIVE.replace("%PRESSES%", str(presses)), arm)


def test_a_stale_save_reads_the_policy_again_and_saves_nothing_over_it(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0009stale", "7", "8", "stale", 1)
    assert [s.get("policy_version") for s in out["saves"]] == [7], "the save did not send the version it was opened with: " + str(out["saves"])
    assert out["reads"] >= 1, "the overview was not read again after the refusal"
    assert out["sessions"] == "12", "the form does not show the policy as it is now"
    assert T("ent_policy_changed") in out["text"], "the page does not say the policy was changed: " + out["text"][-300:]


def test_after_a_save_the_next_save_sends_the_version_it_stored(hub, tmp_path):
    # the save's reply and the overview read after it both say 9
    out = _run(hub, tmp_path, "w4lx0009chain", "7", "9", "ok", 2)
    assert [s.get("policy_version") for s in out["saves"]] == [7, 9], out["saves"]
    assert T("ent_policy_changed_after_save") not in out["text"], out["text"][-300:]


def test_a_save_by_someone_else_right_after_mine_is_shown_not_overwritten(hub, tmp_path):
    # review probe: my save stored 9, another administrator's save made 10 (12 sessions a user) before the page read again
    out = _run(hub, tmp_path, "w4lx0009race", "7", "10", "ok", 2)
    assert out["sessions"] == "12", "the form still shows my values next to the newer version"
    assert T("ent_policy_changed_after_save") in out["text"], "the page does not say the policy changed: " + out["text"][-300:]
    assert [(s.get("policy_version"), s["policy"]["sessions"]["max_sessions_per_user"]) for s in out["saves"]] == [(7, 10), (10, 12)], out["saves"]


def test_a_failed_read_after_a_save_keeps_the_version_that_save_stored(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0009readfail", "7", '"fail"', "ok", 2)
    assert [s.get("policy_version") for s in out["saves"]] == [7, 9], out["saves"]


def test_a_hub_without_versions_saves_as_before(hub, tmp_path):
    out = _run(hub, tmp_path, "w4lx0009old", "null", "null", "ok", 1, r="null")
    assert len(out["saves"]) == 1 and "policy_version" not in out["saves"][0], out["saves"]


def test_a_siem_save_in_between_is_followed_by_the_version_read_again(hub, tmp_path):
    # the SIEM save stores policy (lane srv-a contract): the policy form saved after it sends the version read after it
    arm = ARM.replace("%V1%", "7").replace("%V2%", "8").replace("%SAVE%", "ok").replace("%R%", "9")
    out = drive(hub + "#enterprise/overview", tmp_path, "w4lx0009siem", VIA_SIEM, arm)
    assert [s.get("policy_version") for s in out["saves"]] == [8], out["saves"]
