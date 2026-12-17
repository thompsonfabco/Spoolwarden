"""X0316. General settings must only offer webhooks to eligible sessions."""
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import hub  # noqa: F401
from w2c01_lib import drive


SCRIPT = """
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
const denied = [
  {enabled: true, login_required: false, user: null, permissions: null},
  {...allowed, login_required: true, user: null},
  {...allowed, restricted: true},
  {...allowed, permissions: {"system.settings": 1}},
  {...allowed, permissions: null},
];
const offered = denied.map(state => Boolean(panel(state)));
const before = calls("/webhooks").length;
const prompt = !!$("dialog[open]");
const local = Boolean(panel({enabled: false}));
core.setState(initial);
await unlockWithCode();
const hooks = panel(allowed);
if (!hooks) return {offered, local, before, prompt, missing: true};
document.body.append(hooks);
const path = "/setup/api/webhooks";
const entry = {id: "w1", version: 3, enabled: true, url: "https://example.org/old", kinds: ["backup.finished"]};
window.__fake["GET " + path] = () => ({json: {rules: [entry], kinds: entry.kinds, deliveries: []}});
window.__fake["POST " + path] = () => ({json: {signing_key: "temporary-key"}});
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
const stale = !!$("input", hooks) || hooks.textContent.includes(entry.url) || hooks.textContent.includes("temporary-key");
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
const late = !!$("input", hooks) || hooks.textContent.includes(entry.url);
const count = calls(path).length;
session(denied[0]);
hooks.open = true;
await sleep(120);
return {offered, local, before, prompt, reads, id: write.id, url: write.url, stale, late,
        retried: calls(path).length !== count, visible: !!$("input", hooks)};
"""


def test_webhook_form_requires_an_eligible_session(hub, tmp_path):
    result = drive(hub, tmp_path, "webhook_access", SCRIPT)
    assert result == {"offered": [False] * 5, "local": True, "before": 0, "prompt": False, "reads": 1,
                      "id": "w1", "url": "https://example.org/new", "stale": False,
                      "late": False, "retried": False, "visible": False}
