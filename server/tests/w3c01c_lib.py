"""Driver of the wave 3 lane c01 group C page tests: w2c01_lib.drive with the script wrapped so that a wait that times out reports
what the page showed (its address, main text, open dialogs and the requests it made), not only what it waited for."""
from __future__ import annotations

from pathlib import Path

from w2c01_lib import drive as _drive

WRAP_HEAD = """
const __dump = () => JSON.stringify({ hash: location.hash, main: ($("main") || document.body).textContent.replace(/\\s+/g, " ").slice(0, 500),
  dialogs: $$("dialog[open]").map((d) => d.textContent.replace(/\\s+/g, " ").slice(0, 200)), calls: (window.__calls || []).map((c) => c.key + ":" + c.answer).slice(-12) });
try {
"""  # opens the try block of the wrapped page script
WRAP_TAIL = """
} catch (e) { throw new Error(e.message + " | page: " + __dump()); }
"""  # closes it: a failure carries the page state


def drive(url: str, tmp_path: Path, name: str, script: str, arm: str = "", width: int = 1280) -> dict:
    """`w2c01_lib.drive` with a failure that says what the page was showing."""
    return _drive(url, tmp_path, name, WRAP_HEAD + script + WRAP_TAIL, arm, width)


WEB_HEAD = """
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const calls = (part) => window.__calls.filter((c) => c.key.includes(part));
const T = (k, v) => SW.t(k, v);
const __dump = () => JSON.stringify({ hash: location.hash, main: ($("main") || document.body).textContent.replace(/\\s+/g, " ").slice(0, 500),
  dialogs: $$("dialog[open]").map((d) => d.textContent.replace(/\\s+/g, " ").slice(0, 200)), calls: (window.__calls || []).map((c) => c.key + ":" + c.answer).slice(-12) });
try {
"""  # the phone web app's script prelude: lookups, the page's text function, and the try block that reports the page state on a failure


def drive_web(url: str, tmp_path: Path, script: str, arm: str = "", width: int = 1280) -> dict:
    """The wave 2 transport wrapper (w2c01_init.js: watch, hold, fake or patch the page's requests) on the phone web app at `url`
    (a served_web / served_printers address), `arm` after it; `script` is the body of an async function."""
    from test_web_app_audit import _drive as web_drive
    init = (Path(__file__).resolve().parent / "w2c01_init.js").read_text("utf-8") + "\n" + arm
    return web_drive(url, tmp_path, WEB_HEAD + script + WRAP_TAIL, width, "light", init_js=init)


PROD_ARM = """
window.__rejected = [];
window.addEventListener("unhandledrejection", (e) => { window.__rejected.push(String(e.reason && e.reason.message || e.reason)); });
window.__fake["GET /setup/api/production/status"] = () => ({ json: { state: "ENABLED", capabilities: ["auto_start"], auto_start_enabled: true } });
window.__fake["GET /setup/api/production/automation/status"] = () => ({ json: { latches: [{ scope_kind: "pool", scope_id: "pool-1", armed: true }], admitted_commands: [] } });
window.__fake["GET /setup/api/production/work-orders"] = () => ({ json: { work_orders: [] } });
window.__fake["GET /setup/api/production/tasks"] = () => ({ json: { tasks: [{ task_id: "t-1", task_kind: "bed_clearance", state: "open", printer_id: "P-A", revision: 1 }] } });
window.__fake["GET /setup/api/production/shift-handoffs"] = () => ({ json: { handoffs: [{ handoff_id: "h-1", notes: "Shift A clear", created_at: "2026-12-01T00:00:00Z", acknowledged_at: null }] } });
window.__fake["GET /setup/api/production/jobs/J1"] = () => ({ json: { id: "J1", state: "queued", owner_id: "o-1", revision: 1 } });
window.__fake["POST /setup/api/production/jobs/J1/validate"] = () => ({ status: 409, json: { error: "validate boom" } });
window.__fake["POST /setup/api/production/exports"] = () => ({ status: 500, json: { error: "export boom" } });
"""  # transport controls: the production routes answered by the test, the validate and export routes refused

PROD_USER = """
function asUser(perms) {
  const pm = S.modules.find((m) => m.name === "print_management");
  if (pm) pm.on = true; else S.modules.push({ name: "print_management", on: true });
  S.enterprise = { user: { id: "op-1", role: "operator" }, permissions: perms };
}
const buttons = (actions) => $$(actions.map((a) => `[data-action="${a}"]`).join(","));
"""  # page helpers: the Enterprise user and a lookup of buttons by data-action
