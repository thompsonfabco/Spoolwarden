"""X0316. General settings must only offer webhooks to eligible sessions."""
import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive


# page script shared by the webhook tests: opens the Settings group under a chosen sign-in state
COMMON = """
await pageUp();
const core = await import("/setup/setup_core.js");
const {groupGeneral} = await import("/setup/setup_settings_general.js");
const initial = core.getState(), user = {username: "operator"};
const allowed = {enabled: true, user, rbac: false, permissions: {"system.settings": 2}};
function session(enterprise) {
  core.setState({...initial, enterprise, enterprise_user: enterprise.user || null});
}
function panel(enterprise) {
  session(enterprise);
  const group = groupGeneral({g: {values: {server_name: "Workshop"}}});
  return $$("summary", group._after).find(el => el.textContent.includes(T("hook_title")))?.parentElement;
}
const path = "/setup/api/webhooks";
const entry = {id: "w1", version: 3, enabled: true, url: "https://example.org/old", kinds: ["backup.finished"]};
window.__fake["GET " + path] = () => ({json: {rules: [entry], kinds: entry.kinds, deliveries: []}});
window.__fake["POST " + path] = () => ({json: {signing_key: "temporary-key"}});
function exposed(hooks) {
  return !!$("input", hooks) || hooks.textContent.includes(entry.url) || hooks.textContent.includes("temporary-key");
}
"""

# page script: which sign-in states are offered the webhook panel
SCRIPT = COMMON + """
const denied = [
  {enabled: true, login_required: false, user: null, permissions: null},
  {...allowed, login_required: true, user: null},
  {...allowed, restricted: true},
  {...allowed, permissions: {"system.settings": 1}},
  {...allowed, rbac: true, permissions: {"system.settings": 1}},
  {...allowed, permissions: null},
];
const offered = denied.map(state => Boolean(panel(state)));
const before = calls("/webhooks").length;
const prompt = !!$("dialog[open]");
const local = Boolean(panel({enabled: false}));
const writableWithoutRbac = Boolean(panel(allowed));
core.setState(initial);
await unlockWithCode();
const hooks = panel({...allowed, rbac: true});
if (!hooks) return {offered, local, before, prompt, missing: true};
document.body.append(hooks);
hooks.open = true;
const edit = await until(() => btnIn(hooks, T("common_edit")), "edit subscription", 70);
const reads = calls("GET " + path).length;
edit.click();
const url = $("input", hooks);
typeInto(url, "https://example.org/new");
btnIn(hooks, T("hook_save")).click();
await until(() => hooks.textContent.includes("temporary-key"), "saved key", 70);
const write = JSON.parse(calls("POST " + path)[0].body);
window.__fake["POST " + path] = () => ({status: 403, json: {error: "Session ended"}});
btnIn(hooks, T("hook_save")).click();
await until(() => hooks.textContent.includes("Session ended"), "session refusal", 70);
const stale = exposed(hooks);
hooks.open = false;
await sleep(80);
const pending = window.__hold["GET " + path] = [];
hooks.open = true;
await until(() => pending.length, "pending subscription read", 70);
hooks.open = false;
await sleep(80);
pending.shift()();
delete window.__hold["GET " + path];
await sleep(120);
const late = exposed(hooks);
const count = calls(path).length;
session(denied[0]);
hooks.open = true;
await sleep(120);
return {offered, local, writableWithoutRbac, before, prompt, reads, id: write.id, version: write.version, url: write.url, stale, late,
        retried: calls(path).length !== count, visible: !!$("input", hooks)};
"""


def test_webhook_form_requires_an_eligible_session(hub, tmp_path):
    result = drive(hub, tmp_path, "webhook_access", SCRIPT)
    assert result == {"offered": [False] * 6, "local": True, "writableWithoutRbac": True,
                      "before": 0, "prompt": False, "reads": 1,
                      "id": "w1", "version": 3, "url": "https://example.org/new", "stale": False,
                      "late": False, "retried": False, "visible": False}


def test_local_webhook_unlock_and_denied_refresh(hub, tmp_path):
    result = drive(hub, tmp_path, "webhook_local", COMMON + """
const hooks = panel({enabled: false});
document.body.append(hooks);
hooks.open = true;
const input = await until(() => $("dialog[open] input[name=code]"), "webhook unlock prompt");
const before = calls(path).length;
typeInto(input, "__CODE__");
const dialog = input.closest("dialog");
(btnIn(dialog, T("unlock_continue")) || btnIn(dialog, T("unlock_button"))).click();
const save = await until(() => btnIn(hooks, T("hook_save")), "unlocked webhook form");
const reads = calls("GET " + path);
const coded = reads.length === 1 && reads[0].headers["X-Setup-Code"] === "__CODE__";
btnIn(hooks, T("common_edit")).click();
save.click();
await until(() => hooks.textContent.includes("temporary-key"), "first signing key");
window.__fake["GET " + path] = () => ({status: 401, json: {error: "Read denied"}});
btnIn(hooks, T("common_edit")).click();
btnIn(hooks, T("hook_save")).click();
await until(() => hooks.textContent.includes("Read denied"), "denied refresh");
return {before, coded, stale: exposed(hooks), reads: calls("GET " + path).length};
""")
    assert result == {"before": 0, "coded": True, "stale": False, "reads": 3}


@pytest.mark.parametrize("status", [403, 429])
def test_saved_webhook_refresh_relocks_without_reposting(hub, tmp_path, status):
    result = drive(hub, tmp_path, "webhook_refresh_lock", COMMON + """
await unlockWithCode();
const hooks = panel({enabled: false});
document.body.append(hooks);
hooks.open = true;
const edit = await until(() => btnIn(hooks, T("common_edit")), "edit subscription");
edit.click();
btnIn(hooks, T("hook_save")).click();
await until(() => hooks.textContent.includes("temporary-key"), "first signing key");
const writes = () => calls("POST " + path).length;
const before = writes();
let locks = 0;
document.addEventListener("sw:lock", e => { if (e.detail === "locked") locks++; });
window.__fake["GET " + path] = () => ({status: __STATUS__, json: {field: "code", error: "Unlock required"}});
btnIn(hooks, T("common_edit")).click();
btnIn(hooks, T("hook_save")).click();
await until(() => calls("GET " + path).length === 3 && !exposed(hooks), "clear refused refresh");
const input = $("dialog[open] input[name=code]");
const locked = SW.lock.state === "locked" && !hooks.open && !!input;
if (locked) {
  typeInto(input, "__CODE__");
  btnIn(input.closest("dialog"), T("unlock_continue")).click();
  await until(() => SW.lock.state === "unlocked" && !$("dialog[open]"), "unlock after save");
}
return {locked, locks, before, writes: writes() - before, reads: calls("GET " + path).length,
        exposed: exposed(hooks), open: hooks.open};
""".replace("__STATUS__", str(status)))
    assert result == {"locked": True, "locks": 1, "before": 1, "writes": 1, "reads": 3,
                      "exposed": False, "open": False}


@pytest.mark.parametrize("method", ["POST", "GET"], ids=["save", "refresh"])
def test_webhook_relock_discards_pending_response(hub, tmp_path, method):
    result = drive(hub, tmp_path, "webhook_relock", COMMON + """
await unlockWithCode();
const hooks = panel(allowed);
document.body.append(hooks);
hooks.open = true;
const edit = await until(() => btnIn(hooks, T("common_edit")), "edit subscription");
edit.click();
btnIn(hooks, T("hook_save")).click();
await until(() => hooks.textContent.includes("temporary-key"), "first signing key");
btnIn(hooks, T("common_edit")).click();
const key = "__METHOD__ " + path;
const pending = window.__hold[key] = [];
btnIn(hooks, T("hook_save")).click();
await until(() => pending.length, "pending " + key);
const count = calls(path).length;
SW.setLock("locked");
const stale = exposed(hooks);
delete window.__hold[key];
pending.shift()();
await sleep(120);
return {stale, late: exposed(hooks), open: hooks.open, retried: calls(path).length !== count};
""".replace("__METHOD__", method))
    assert result == {"stale": False, "late": False, "open": False, "retried": False}


@pytest.mark.parametrize("held, key", [("false", "hook_blocked"), ("true", "hook_blocked_enterprise")],
                         ids=["free", "enterprise"])
def test_a_blocked_address_is_said_after_a_save_and_in_the_list(hub, tmp_path, held, key):
    result = drive(hub, tmp_path, "webhook_blocked", COMMON + """
window.__fake["GET " + path] = () => ({json: {rules: [entry], kinds: entry.kinds, deliveries: [], blocked: {w1: "the-hub"}, held: __HELD__}});
window.__fake["POST " + path] = () => ({json: {signing_key: "temporary-key", blocked: "the-hub", held: __HELD__}});
await unlockWithCode();
const hooks = panel(allowed);
document.body.append(hooks);
hooks.open = true;
const edit = await until(() => btnIn(hooks, T("common_edit")), "edit subscription");
const words = T("__KEY__");
const times = () => hooks.textContent.split(words).length - 1;
const listed = times();
edit.click();
btnIn(hooks, T("hook_save")).click();
await until(() => hooks.textContent.includes("temporary-key"), "saved key", 70);
await sleep(120);
return {listed, saved: times()};
""".replace("__HELD__", held).replace("__KEY__", key))
    assert result == {"listed": 1, "saved": 2}
