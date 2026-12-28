"""Settings > Security on the Hub page, in a real headless browser: the rows in their sub-blocks with the row ids of the
shared security table; the trusted-computer switch (GET trust, POST trust/enabled) and the question before it goes off,
as on the Devices tab; the moved fields and the passphrase sent to their old routes; the web app rows only with Web access
or Remote access on; backup encryption and automatic updates as states with their links; the folded "Always on" list from
catalogue keys; and the Enterprise line only with an Enterprise feature on. The group is built by setup_settings.js
(groupSecurity). The Hub's side is a stub here: the page's `api` is wrapped, so trust, trust/enabled, backups/list,
settings/general, passphrase and backups/password answer from the test (each Security write must carry the unlocked
code: the stub notes whether it did, the tests assert it, and a write without it is refused as the Hub would), the features the test sets stay in every fresh read
of the state, and the group is drawn with the Web access and Remote access states the test sets. The same skip rules as the page audit: no Node 22 or no browser is a skip (a failure with AUT5_REQUIRED=1)."""
from __future__ import annotations

import re

import pytest

from spoolwarden import config
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import _drive, T, TEXTS, hub  # noqa: F401
from test_hub_settings import PRELUDE
from test_setup_page import STATIC

# the "Always on" lines of the page, in order (SEC_ALWAYS); tests/test_security_table.py holds the table to the same keys
ALWAYS = re.findall(r'"(settings_security_always_[a-z_]+)"', re.search(r"^const SEC_ALWAYS = \[(.*?)\];",
                    (STATIC / "setup_settings_system.js").read_text(encoding="utf-8"), re.S | re.M).group(1))


HELPERS = r"""
// the stub Hub: every request the group makes is recorded; the trust switch and the backup password are the test's
const { callLoadGroup: loadGroup } = await import("/setup/setup_settings_ui.js");
const { getState, setState } = await import("/setup/setup_core.js");
const calls = [];
const codes = [];             // [route, whether it carried the unlocked code], one per Security write
const jsonResp = (status, data) => new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
const coded = (path, body) => { const ok = !!body && body.code === "__CODE__"; codes.push([path, ok]);
  if (!ok) return { err: jsonResp(403, { error: "wrong code", field: "code" }) }; const { code, ...rest } = body; return { rest }; };
const trust = { enabled: true };
const plan = { web: true, remote: false, password: false, backupsFail: false, backupsLocked: false, trustFail: false, governed: false, idle: null, trusted: false };
const modules = {};          // the features the test switched; a fresh read of the state (loadGroup fresh) keeps them
const withModules = (list) => [...list.filter((m) => !(m.name in modules)), ...Object.entries(modules).map(([name, on]) =>
  ({ name, title: name, description: "", needs: [], optional_ai: false, on }))];
const realFetch = globalThis.fetch.bind(globalThis);
globalThis.fetch = async (input, init = {}) => {
  const url = typeof input === "string" ? input : input.url;
  const prefix = "/setup/api/";
  if (!url.startsWith(prefix)) return realFetch(input, init);
  const path = url.slice(prefix.length);
  const body = init.body ? JSON.parse(init.body) : undefined;
  if (path === "state" && body === undefined) { const r = await realFetch(input, init); const s = await r.json(); return jsonResp(r.status, { ...s, modules: withModules(s.modules) }); }
  if (path === "settings/general" && body === undefined) { const r = await realFetch(input, init); const g = await r.json(); return jsonResp(r.status, { ...g, web_on: plan.web, remote_on: plan.remote, ...(plan.byPolicy ? { code_by_policy: true } : {}), ...(plan.lanPublic ? { lan_public: true } : {}),
    values: { ...g.values, ...(plan.idle === null ? {} : { "security.device_idle_days": plan.idle }), ...plan.publicFlags } }); }
  if (path === "trust" && body === undefined) {
    if (plan.trustFail) return jsonResp(500, { error: "no answer" });
    const { days } = await (await realFetch(input, init)).json();
    if (plan.governed) return jsonResp(200, { enabled: false, trusted: false, id: null, name: null, expires: null, days, governed: true });
    return jsonResp(200, { enabled: trust.enabled, trusted: !!plan.trusted, id: plan.trusted ? "t1" : null, name: null, expires: null, days });
  }
  if (path === "trust/enabled") { const r = coded(path, body); if (r.err) return r.err; calls.push(["trust/enabled", r.rest]); trust.enabled = r.rest.enabled; return jsonResp(200, {}); }
  if (path === "backups/list") {
    calls.push(["backups/list"]);
    if (plan.backupsLocked) return jsonResp(403, { error: "wrong code", field: "code" });
    if (plan.backupsFail) return jsonResp(500, { error: "no answer" });
    return jsonResp(200, { backups: [], keep_days: 30, folder: "/var/backups", password_set: plan.password });
  }
  if (path === "settings/general" && body && body.values) { const r = coded(path, body); if (r.err) return r.err; calls.push(["general", r.rest.values]);
    const both = r.rest.values["web.public_changes"];
    if (plan.publicFlags && both !== undefined) plan.publicFlags = { "web.printer_changes": both, "web.public_changes": both };
    return jsonResp(200, { ok: true, keys: Object.keys(body.values), restarts: false, applies: false }); }
  if (path === "backups/password") { const r = coded(path, body); if (r.err) return r.err; calls.push(["backups/password", r.rest]); plan.password = true; return jsonResp(200, {}); }
  if (path === "backups/password/remove") { const r = coded(path, body); if (r.err) return r.err; calls.push(["backups/password/remove"]); plan.password = false; return jsonResp(200, {}); }
  if (path === "passphrase") { const r = coded(path, body); if (r.err) return r.err; calls.push(["passphrase", r.rest]); return jsonResp(200, {}); }
  return realFetch(input, init);
};
const setModule = (name, on) => { modules[name] = on; const cur = getState(); if (cur) setState({ ...cur, modules: withModules(cur.modules) }); };
const redraw = async () => {
  await loadGroup("security", { fresh: true });
  await until(() => $('#set-security [data-row="backup_password"][data-read]'), "the security group");
  await sleep(100);
};
const grp = () => $("#set-security");
const rows = () => [...document.querySelectorAll("#set-security [data-row]")].map((r) => r.dataset.row);
const sw = () => $('#set-security [data-row="trusted"] input[role="switch"]');
const ready = async () => { await loaded(); await unlock(); await redraw(); };
"""


def _drive_security(hub, tmp_path, body, before="", width=1280):
    script = PRELUDE + HELPERS + before + "\nawait ready();\nconst out = {};\n" + body + "\nreturn out;\n"
    return _drive(hub, tmp_path, script, width=width)


def test_the_rows_are_in_their_sub_blocks_with_the_ids_of_the_security_table(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
out.title = text($("#set-security .group__title"));
out.headings = [...document.querySelectorAll("#set-security .settings__heading")].map(text);
out.rows = rows();
out.trustedLink = $('#set-security a[href="#devices"]') ? text($('#set-security a[href="#devices"]')) : null;
out.form = grp().tagName === "FORM";
out.save = text($("#set-security .group__foot [type=submit]"));
""")
    assert page["title"] == T("settings_group_security")
    assert page["headings"] == [T("settings_security_changes"), T("settings_security_reach"), T("devices_paired_title"),
                                T("settings_security_web"), T("settings_security_backups")]
    assert page["rows"] == ["require_code", "code_tries", "trusted", "trusted_days", "setup_code_new", "lan", "hosts", "private_only", "mdns", "devices_link", "device_idle_days", "public_changes",
                            "push", "passphrase_required", "login_tries", "connector_days", "passphrase", "backup_password",
                            "auto_updates"] + [k.replace("settings_security_", "") for k in ALWAYS]
    assert page["trustedLink"] == T("settings_security_trusted_see")
    assert page["form"] is True and page["save"] == T("settings_security_save")


def test_a_new_setup_code_is_shown_once_and_taken_into_use_on_the_second_press(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const button = (name) => [...document.querySelectorAll("dialog[open] button")].find((b) => text(b) === name);
const press = () => $('#set-security [data-row="setup_code_new"] [data-action="new-setup-code"]').click();
const offered = async () => { await until(() => $("dialog[open] [data-new-code]"), "the new code"); return text($("dialog[open] [data-new-code]")); };
press();
const first = await offered();
out.shape = /^\d{4}-\d{4}$/.test(first);
button("__CANCEL__").click();
await until(() => !$("[data-new-code]"), "the code to leave the page");
out.afterCancel = document.body.innerHTML.includes(first);
out.heldAfterCancel = SW.lock.code === "__CODE__";
press();
const second = await offered();
button("__USE__").click();
await until(() => !$("[data-new-code]"), "the code taken into use");
await until(() => $('#set-security [data-row="setup_code_new"] a[href="#devices"]'), "what is said");
out.afterUse = document.body.innerHTML.includes(second);
out.held = SW.lock.code === second;
out.said = text($('#set-security [data-row="setup_code_new"] .result'));
// the next change goes through with what the page holds, nothing typed
const r = await realFetch("/setup/api/setup-code/new", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code: SW.lock.code }) });
out.next = r.status;
out.asked = !!$("dialog[open]");
out.explain = text($('#set-security [data-row="setup_code_new"] p'));
""".replace("__CANCEL__", T("common_cancel")).replace("__USE__", T("settings_security_new_code_confirm")))
    assert page["shape"] is True
    assert page["afterCancel"] is False and page["heldAfterCancel"] is True
    assert page["afterUse"] is False and page["held"] is True
    assert T("settings_security_new_code_done") in page["said"] and T("settings_security_trusted_see") in page["said"]
    assert page["next"] == 200 and page["asked"] is False
    assert "setup-code --new" in page["explain"] and "{" not in page["explain"]


def test_the_moved_fields_and_the_passphrase_go_to_their_old_routes(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const sec = grp();
type(sec, "web.lan", "192.168.0.0/16 10.0.0.0/8");
type(sec, "setup.hosts", "hub.example");
const chk = sec.elements["web.public_changes"];
out.was = chk.checked;
chk.click();
type(sec, "passphrase", "twelve chars ok");
type(sec, "again", "twelve chars ok");
const before = calls.length;
$("#set-security [type=submit]").click();
await until(() => calls.filter((c) => c[0] === "general").length === 2 && calls.some((c) => c[0] === "passphrase"), "the saves");
await sleep(200);
out.calls = calls.slice(before).filter((c) => c[0] !== "backups/list");
out.codes = codes;
""")
    assert page["codes"] == [["settings/general", True], ["passphrase", True], ["settings/general", True]]
    assert page["calls"] == [
        ["general", {"setup.hosts": ["hub.example"], "web.public_changes": not page["was"]}],
        ["passphrase", {"passphrase": "twelve chars ok"}],
        ["general", {"web.lan": ["192.168.0.0/16", "10.0.0.0/8"]}],
    ]


def test_the_announcement_shows_on_while_unsaved_and_is_saved_with_an_apply(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const box = grp().elements["security.mdns"];
out.was = box.checked;
out.effect = box.dataset.effect;
box.click();
const before = calls.length;
$("#set-security [type=submit]").click();
await until(() => calls.slice(before).some((c) => c[0] === "general"), "the save");
out.saved = calls.slice(before).filter((c) => c[0] === "general").map((c) => c[1]);
""")
    assert page["was"] is True and page["effect"] == "applies"
    assert page["saved"] == [{"security.mdns": False}]


def test_turning_private_only_off_asks_once_also_together_with_web_push(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const sec = grp();
const box = sec.elements["security.private_only"];
out.was = box.checked;
out.effect = box.dataset.effect;
box.click();
sec.elements["web.push"].click();
const before = calls.length;
$("#set-security [type=submit]").click();
await until(() => $("dialog[open]"), "the question");
out.asked = text($("dialog[open]"));
out.early = calls.slice(before).filter((c) => c[0] === "general").length;
[...document.querySelectorAll("dialog[open] button")].find((b) => text(b) === "__SAVE__").click();
await until(() => calls.slice(before).filter((c) => c[0] === "general").length === 2, "the two saves");
await sleep(200);
out.again = !!$("dialog[open]");
out.saved = calls.slice(before).filter((c) => c[0] === "general").map((c) => c[1]);
""".replace("__SAVE__", T("settings_security_save")))
    assert page["was"] is True and page["effect"] == "applies" and page["early"] == 0 and page["again"] is False
    assert T("settings_security_private_only_confirm_title") in page["asked"]
    assert T("settings_security_private_only_warn") in page["asked"] and T("settings_security_push_explain") in page["asked"]
    assert sorted(page["saved"], key=str) == [{"security.private_only": False}, {"web.push": True}]     # one per effect


def test_with_enterprise_on_private_only_is_shown_on_and_cannot_be_changed(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
setModule("enterprise", true);
await redraw();
const box = grp().elements["security.private_only"];
out.checked = box.checked;
out.disabled = box.disabled;
out.text = text($('#set-security [data-row="private_only"]'));
""")
    assert page["checked"] is True and page["disabled"] is True
    assert T("settings_security_private_only_enterprise") in page["text"]


def test_the_schedule_is_saved_and_web_push_asks_before_it_is_turned_on(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
setModule("updates", true);
await redraw();
out.rows = rows().filter((r) => r === "push" || r === "update_schedule");
const sec = grp();
sec.elements["web.push"].click();
type(sec, "updates.schedule", "weekly");
const before = calls.length;
$("#set-security [type=submit]").click();
await until(() => $("dialog[open]"), "the question");
out.asked = text($("dialog[open]"));
out.early = calls.slice(before).filter((c) => c[0] === "general").length;
[...document.querySelectorAll("dialog[open] button")].find((b) => text(b) === "__ON__").click();
await until(() => calls.slice(before).some((c) => c[0] === "general"), "the save");
out.saved = calls.slice(before).filter((c) => c[0] === "general").map((c) => c[1]);
""".replace("__ON__", T("features_turn_on")))
    assert page["rows"] == ["push", "update_schedule"]
    assert T("settings_security_push_confirm_title") in page["asked"] and page["early"] == 0
    assert page["saved"] == [{"web.push": True, "updates.schedule": "weekly"}]


def test_idle_devices_asks_before_it_is_turned_on_or_shortened_and_sends_nothing_on_no(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const KEY = "security.device_idle_days";
const saved = () => calls.filter((c) => c[0] === "general").map((c) => c[1]);
const button = (name) => [...document.querySelectorAll("dialog[open] button")].find((b) => text(b) === name);
const save = async (days) => { type(grp(), KEY, days); $("#set-security [type=submit]").click(); };
out.shown = grp().elements[KEY].value;
await save("90");
await until(() => $("dialog[open]"), "the question");
out.asked = text($("dialog[open]"));
button("__NO__").click();
await until(() => !$("dialog[open]"), "the question closed");
await sleep(100);
out.afterNo = saved();
await save("90");
await until(() => $("dialog[open]"), "the question again");
button("__ON__").click();
await until(() => saved().length === 1, "the save");
plan.idle = 90;
await redraw();
await save("180");                       // longer: no question
await until(() => saved().length === 2, "the longer number");
await redraw();
await save("30");                        // shorter: asks
await until(() => $("dialog[open]"), "the question for a shorter number");
out.shorter = text($("dialog[open]"));
button("__NO__").click();
await until(() => !$("dialog[open]"), "closed");
await redraw();
await save("3");                         // out of range: refused at the field
await sleep(200);
out.refused = !$("dialog[open]") && text($("#set-security"));
out.saved = saved();
""".replace("__ON__", T("features_turn_on")).replace("__NO__", T("common_cancel")))
    assert page["shown"] == "0" and page["afterNo"] == []
    assert T("settings_security_device_idle_days_warn") in page["asked"]
    assert T("settings_security_device_idle_days_warn") in page["shorter"]
    assert T("settings_security_device_idle_days_error") in page["refused"]
    assert page["saved"] == [{"security.device_idle_days": 90}, {"security.device_idle_days": 180}]


def test_a_short_or_mismatched_passphrase_sends_nothing(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const sec = grp();
type(sec, "passphrase", "short");
type(sec, "again", "short");
const before = calls.length;
$("#set-security [type=submit]").click();
await sleep(400);
out.short = { calls: calls.length - before, error: text($(".field__error", sec.elements.passphrase.closest(".field"))) };
type(sec, "passphrase", "long enough passphrase");
type(sec, "again", "another long passphrase");
$("#set-security [type=submit]").click();
await sleep(400);
out.mismatch = { calls: calls.length - before, error: text($(".field__error", sec.elements.again.closest(".field"))) };
""")
    assert page["short"] == {"calls": 0, "error": T("settings_passphrase_new_error", count=5)}
    assert page["mismatch"] == {"calls": 0, "error": T("field_error_passphrase_mismatch")}


def test_a_wrong_current_code_on_a_trusted_computer_is_said_at_the_field(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
plan.trusted = true;
SW.setLock("trusted", { trustId: "t1", until: "2027-01-01" });
const open = () => [...document.querySelectorAll("dialog[open]")];
const press = () => $('#set-security [data-row="setup_code_new"] [data-action="new-setup-code"]').click();
const send = async (code) => {
  const c = $("dialog[open] [name=current]");
  c.value = code; c.dispatchEvent(new Event("input", { bubbles: true }));
  $('dialog[open] [data-action="confirm"]').click();
  await sleep(100);
  await until(() => !$('dialog[open] [aria-busy="true"]'), "the answer");
  await sleep(100);
  return open().map(text).join(" | ");
};
press();
await until(() => $("dialog[open] [name=current]"), "the question for the current code");
out.wrong = await send("__WRONG__");
out.dialogs = open().length;
out.state = SW.lock.state;
await send("__CODE__");
await until(() => $("dialog[open] [data-new-code]"), "the new code");
$('dialog[open] [data-action="cancel"]').click();
await until(() => !$("dialog[open]"), "the dialog closed");
press();
await until(() => $("dialog[open] [name=current]"), "the question again");
for (let i = 0; i < 5; i++) out.last = await send("__WRONG__");
out.end = [open().length, SW.lock.state];
""".replace("__WRONG__", "00000000"))
    assert T("unlock_error_tries", count=4).split("`")[0] in page["wrong"]
    assert page["dialogs"] == 1 and page["state"] == "trusted"
    assert T("unlock_error_lockout", time="|").split("|")[0] in page["last"]
    assert page["end"] == [1, "trusted"]


def test_the_trusted_switch_asks_before_off_and_sends_trust_enabled(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
out.start = { checked: sw().checked, label: text($('#set-security [data-row="trusted"] .toggle__label')),
  hint: text($('#set-security [data-row="trusted"] .toggle__hint')) };
const before = calls.length;
const trustCalls = () => calls.slice(before).filter((c) => c[0] === "trust/enabled");
sw().click();
let dlg = await until(() => $("dialog[open]"), "the question before off");
out.ask = { title: text($(".dialog__title", dlg)), body: text($(".dialog__text", dlg)), confirm: text($('[data-action="confirm"]', dlg)) };
$('[data-action="cancel"]', dlg).click();
await until(() => !$("dialog[open]"), "the question to close");
await sleep(200);
out.cancelled = { checked: sw().checked, calls: trustCalls().length };
sw().click();
dlg = await until(() => $("dialog[open]"), "the question again");
$('[data-action="confirm"]', dlg).click();
await until(() => trustCalls().length === 1, "the switch off");
await until(() => text($('#set-security [data-row="trusted"] .result__text')), "the result");
out.off = { call: trustCalls()[0], checked: sw().checked, result: text($('#set-security [data-row="trusted"] .result__text')) };
sw().click();
await until(() => trustCalls().length === 2, "the switch on");
await sleep(200);
out.on = { call: trustCalls()[1], dialog: !!$("dialog[open]"), checked: sw().checked };
out.codes = codes;
""")
    assert page["codes"] == [["trust/enabled", True], ["trust/enabled", True]]
    assert page["start"] == {"checked": True, "label": T("settings_security_trusted_label"), "hint": T("settings_security_trusted_explain", count=90)}
    assert page["ask"] == {"title": T("devices_off_title"), "body": T("devices_off_body"), "confirm": T("common_turn_off")}
    assert page["cancelled"] == {"checked": True, "calls": 0}
    assert page["off"] == {"call": ["trust/enabled", {"enabled": False}], "checked": False, "result": T("devices_trusted_off_done")}
    assert page["on"] == {"call": ["trust/enabled", {"enabled": True}], "dialog": False, "checked": True}


def test_an_unread_trust_state_says_so_and_shows_no_switch(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
plan.trustFail = true;
await redraw();
out.row = text($('#set-security [data-row="trusted"]'));
out.switch = !!sw();
""")
    assert page == {"row": T("settings_security_trusted_unknown"), "switch": False}


def test_the_web_rows_show_only_with_web_access_or_remote_access_on(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const look = () => ({ rows: rows().filter((r) => r === "public_changes" || r === "passphrase"),
  heading: [...document.querySelectorAll("#set-security .settings__heading")].map(text).includes(SW.t("settings_security_web")) });
out.web = look();
plan.web = false; plan.remote = false;
await redraw();
out.neither = look();
plan.remote = true;
await redraw();
out.remote = look();
""")
    assert page["web"] == {"rows": ["public_changes", "passphrase"], "heading": True}
    assert page["neither"] == {"rows": [], "heading": False}
    assert page["remote"] == {"rows": ["passphrase"], "heading": True}        # printer changes need Web access itself


def test_backup_encryption_and_automatic_updates_show_their_state_and_link_where_they_change(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const line = (id) => $(`#set-security [data-row="${id}"]`);
const state = () => ({ read: line("backup_password").dataset.read, text: text($(".settings__sec-line", line("backup_password"))),
  link: $("a", line("backup_password")).getAttribute("href") });
out.plain = state();
plan.password = true;
await redraw();
out.encrypted = state();
plan.backupsFail = true;
await redraw();
out.failed = state();
setModule("updates", false);
await redraw();
out.updatesOff = { text: text($(".settings__sec-line", line("auto_updates"))), link: $("a", line("auto_updates")).getAttribute("href") };
setModule("updates", true);
await redraw();
out.updatesOn = text($(".settings__sec-line", line("auto_updates")));
""")
    label = T("settings_security_backup_password_label")
    assert page["plain"] == {"read": "off", "text": label + " " + T("settings_security_backup_off"), "link": "#settings/backups"}
    assert page["encrypted"] == {"read": "on", "text": label + " " + T("settings_security_backup_on"), "link": "#settings/backups"}
    assert page["failed"]["read"] == "error" and page["failed"]["text"] == label + " " + T("settings_security_backup_unknown")
    assert page["updatesOff"] == {"text": T("settings_security_auto_updates_label") + " " + T("status_off"), "link": "#features/updates"}
    assert page["updatesOn"] == T("settings_security_auto_updates_label") + " " + T("status_on")


def test_a_backup_password_set_in_backups_turns_the_security_line_to_encrypted(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const line = () => $('#set-security [data-row="backup_password"]');
out.before = line().dataset.read;
const form = await until(() => $("#set-backups-password"), "the backup password form");
type(form, "backup_password", "a long backup password");
type(form, "backup_password_again", "a long backup password");
form.requestSubmit();
await until(() => line() && line().dataset.read === "on", "the security line to follow the backup password");
out.after = { read: line().dataset.read, text: text($(".settings__sec-line", line())), set: calls.filter((c) => c[0] === "backups/password").length,
  sent: calls.filter((c) => c[0] === "backups/password").map((c) => c[1]), coded: codes.filter((c) => c[0] === "backups/password").map((c) => c[1]) };
""")
    assert page["before"] == "off"
    assert page["after"] == {"read": "on", "text": T("settings_security_backup_password_label") + " " + T("settings_security_backup_on"), "set": 1,
                             "sent": [{"password": "a long backup password"}], "coded": [True]}      # the write carried the unlock code


def test_with_unsaved_edits_the_backup_line_follows_the_password_and_the_edit_the_focus_and_the_mark_stay(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const line = () => $('#set-security [data-row="backup_password"]');
const lan = () => grp().elements["web.lan"];
const mark = () => !$('.subnav__link[data-id="security"] .subnav__dirty').hidden;
const seen = () => ({ read: line().dataset.read, text: text($(".settings__sec-line", line())), value: lan().value, mark: mark() });
type(grp(), "web.lan", "10.9.0.0/16");
const field = lan();
const form = await until(() => $("#set-backups-password"), "the backup password form");
type(form, "backup_password", "a long backup password");
type(form, "backup_password_again", "a long backup password");
form.requestSubmit();
await until(() => line().dataset.read === "on", "the security line to follow the new password");
out.set = seen();
(await until(() => $('[data-action="remove-backup-password"]'), "the Remove button")).click();
(await until(() => $('dialog[open] [data-action="confirm"]'), "the question")).click();
await until(() => line().dataset.read === "off", "the security line to follow the removal");
out.removed = seen();
lan().focus();
plan.password = true;
await loadGroup("security", { quiet: true });
out.focus = { kept: document.activeElement === field, same: lan() === field, read: line().dataset.read };
SW.setLock("locked");
await loadGroup("security", { quiet: true });
await until(() => line().dataset.read === "locked", "the locked line");
out.locked = seen();
""")
    label = T("settings_security_backup_password_label") + " "
    kept = {"value": "10.9.0.0/16", "mark": True}
    assert page["set"] == {"read": "on", "text": label + T("settings_security_backup_on"), **kept}
    assert page["removed"] == {"read": "off", "text": label + T("settings_security_backup_off"), **kept}
    assert page["focus"] == {"kept": True, "same": True, "read": "on"}
    assert page["locked"] == {"read": "locked", "text": label + T("settings_security_backup_locked"), **kept}


@pytest.mark.parametrize("stored", [True, False])
def test_while_enterprise_policy_decides_the_switch_the_row_says_so_and_links_to_enterprise(hub, tmp_path, stored):
    page = _drive_security(hub, tmp_path, r"""
const row = () => $('#set-security [data-row="trusted"]');
trust.enabled = STORED;
plan.governed = true;
await redraw();
out.governed = { text: text($(".settings__sec-line", row())), href: $("a", row()).getAttribute("href"), link: text($("a", row())), switches: row().querySelectorAll('input').length,
  list: text($('.settings__row[data-id="security"] .settings__state')) };
plan.governed = false;
await redraw();
out.back = { checked: sw().checked };
""".replace("STORED", "true" if stored else "false"))
    assert page["governed"] == {"text": T("settings_security_trusted_label") + " " + T("settings_security_governed"), "href": "#enterprise",
                                "link": T("settings_security_enterprise_open"), "switches": 0, "list": T("settings_security_governed")}
    assert page["back"] == {"checked": stored}


def test_a_switch_pressed_after_sign_in_came_on_gives_way_to_the_policy_line(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const row = () => $('#set-security [data-row="trusted"]');
trust.enabled = false;
await redraw();
const plain = window.fetch;
window.fetch = async (u, o) => (String(u).endsWith("/trust/enabled") ? (plan.governed = true, jsonResp(409, { error: "Set by Enterprise policy" })) : plain(u, o));
sw().click();
await until(() => !sw() && row() && text(row()).includes("SAYS"), "the policy line");
out.switches = row().querySelectorAll("input").length;
""".replace("SAYS", T("settings_security_governed")))
    assert page["switches"] == 0


def test_a_refused_code_on_the_backup_read_locks_the_page_instead_of_saying_unknown(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
plan.backupsLocked = true;
await loadGroup("security", { fresh: true });
await until(() => SW.lock.state === "locked", "the page to lock");
await until(() => $('#set-security [data-row="backup_password"][data-read="locked"]'), "the locked line");
out.lock = SW.lock.state;
out.read = $('#set-security [data-row="backup_password"]').dataset.read;
""")
    assert page == {"lock": "locked", "read": "locked"}


def test_while_locked_backup_encryption_is_not_read_and_says_to_unlock(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
SW.setLock("locked");
await sleep(150);
const before = calls.filter((c) => c[0] === "backups/list").length;
await loadGroup("security", { fresh: true });
await until(() => $('#set-security [data-row="backup_password"][data-read="locked"]'), "the locked line");
await sleep(200);
out.read = calls.filter((c) => c[0] === "backups/list").length - before;
out.text = text($('#set-security [data-row="backup_password"] .settings__sec-line'));
""")
    assert page["read"] == 0
    assert page["text"] == T("settings_security_backup_password_label") + " " + T("settings_security_backup_locked")


def test_the_always_on_list_is_folded_and_every_line_is_a_catalogue_text(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const box = $("#set-security .settings__sec-always");
out.open = box.open;
out.summary = text($("summary", box));
out.lines = [...box.querySelectorAll("li")].map((li) => [li.dataset.key, text(li)]);
out.switches = box.querySelectorAll("input, select, button").length;
""")
    assert page["open"] is False and page["summary"] == T("settings_security_always")
    assert [key for key, _ in page["lines"]] == ALWAYS and page["switches"] == 0
    for key, words in page["lines"]:
        assert key.startswith("settings_security_always_") and key in TEXTS and words == T(key), key
    assert len({key for key, _ in page["lines"]}) == len(page["lines"])


def test_the_enterprise_line_shows_only_with_the_enterprise_feature_on(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const line = () => $('#set-security [data-row="enterprise"]');
out.none = !!line();
setModule("enterprise", false);
await redraw();
out.off = !!line();
setModule("enterprise", true);
await redraw();
out.on = line() ? { text: text($("span", line())), href: $("a", line()).getAttribute("href"), link: text($("a", line())) } : null;
out.last = rows().at(-1);
""")
    assert page["none"] is False and page["off"] is False
    assert page["on"] == {"text": T("settings_security_enterprise"), "href": "#enterprise", "link": T("settings_security_enterprise_open")}
    assert page["last"] == "enterprise"


def test_on_a_phone_the_list_shows_the_security_state_and_opens_the_group_alone(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const state = () => text($('.settings__row[data-id="security"] .settings__state'));
out.list = { shown: shown($(".settings__list")), name: text($('.settings__row[data-id="security"] .settings__name')), state: state() };
trust.enabled = false;
await redraw();
out.off = state();
$('.settings__row[data-id="security"]').click();
await until(() => location.hash === "#settings/security" && shown($('.settings__group[data-id="security"]')), "the Security group");
out.open = { list: shown($(".settings__list")), visible: [...document.querySelectorAll(".settings__group")].filter(shown).map((g) => g.dataset.id) };
""", width=320)
    assert page["list"] == {"shown": True, "name": T("settings_group_security"), "state": T("settings_security_state_trusted_on")}
    assert page["off"] == T("settings_security_state_trusted_off")
    assert page["open"] == {"list": False, "visible": ["security"]}


def test_with_only_remote_access_on_the_passphrase_saves_without_printer_changes(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
plan.web = false; plan.remote = true;
await redraw();
const sec = grp();
out.fields = ["web.public_changes", "passphrase", "again"].filter((n) => sec.elements[n]);
type(sec, "passphrase", "remote only phrase");
type(sec, "again", "remote only phrase");
const before = calls.length;
$("#set-security [type=submit]").click();
await until(() => calls.some((c) => c[0] === "passphrase"), "the passphrase save");
await sleep(300);
out.calls = calls.slice(before).filter((c) => c[0] !== "backups/list");
out.codes = codes;
""")
    assert page["codes"] == [["passphrase", True]]
    assert page["fields"] == ["passphrase", "again"]
    assert page["calls"] == [["passphrase", {"passphrase": "remote only phrase"}]]


def test_the_group_is_laid_out_without_sideways_scrolling_on_a_phone(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
location.hash = "#settings/security";
await until(() => shown($('#set-security [data-row="lan"]')), "the security group on its own page");
out.wide = document.documentElement.scrollWidth <= document.documentElement.clientWidth;
""", width=390)
    assert page == {"wide": True}


def test_the_catalogue_has_every_text_the_group_names():
    """The keys the group reads, by name, are in en.json (the rest are shared keys of other groups)."""
    src = (STATIC / "setup_settings_system.js").read_text(encoding="utf-8")
    start, end = src.index("function secTrust("), src.index("function openCustomEntriesDialog(")
    keys = set(re.findall(r'"((?:settings_security|settings_group_security)[a-z_]*)"', src[start:end]))
    keys |= {"settings_group_security"}
    assert len(keys) > 20 and not sorted(k for k in keys if k not in TEXTS), sorted(k for k in keys if k not in TEXTS)


def test_the_paired_devices_block_links_to_the_devices_tab(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const row = $('#set-security [data-row="devices_link"]');
const heads = [...document.querySelectorAll("#set-security .settings__heading")];
const head = heads.find((x) => text(x) === SW.t("devices_paired_title"));
out.link = row ? { text: text($("a", row)), href: $("a", row).getAttribute("href"), inputs: row.querySelectorAll("input, select, button").length } : null;
out.after = head ? head.nextElementSibling === row : null;
$("a", row).click();
await until(() => location.hash === "#devices", "the Devices tab");
out.hash = location.hash;
""")
    assert page["link"] == {"text": T("settings_security_devices_see"), "href": "#devices", "inputs": 0}
    assert page["after"] is True and page["hash"] == "#devices"


def test_the_two_limits_show_what_is_set_and_no_text_says_ninety_days(hub, tmp_path):
    cfg = config.load()
    cfg["trusted"], cfg["security"] = {"days": 30}, {"code_tries": 0}
    config.save(cfg)
    page = _drive_security(hub, tmp_path, r"""
out.fields = [grp().elements["security.code_tries"].value, grp().elements["trusted.days"].value];
out.hint = text($('#set-security [data-row="trusted"] .toggle__hint'));
out.group = text(grp());
SW_LOCK.unlock(null);
const dlg = await until(() => $("dialog[open]"), "the unlock dialog");
out.unlock = text(dlg);
$('[data-action="cancel"]', dlg).click();
location.hash = "#devices";
await until(() => document.body.innerText.includes(SW.t("devices_trusted_explain", { count: 30 })), "the trusted card");
out.card = true;
""")
    assert page["fields"] == ["0", "30"]
    assert page["hint"] == T("settings_security_trusted_explain", count=30)
    assert T("unlock_trust", count=30) in page["unlock"] and page["card"]
    assert not re.search(r"\b90\b", page["group"] + page["unlock"])


def test_no_limit_for_one_address_is_asked_first_and_no_saves_nothing(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const sec = grp();
type(sec, "security.code_tries", "0");
const before = calls.length;
const sent = () => calls.slice(before).filter((c) => c[0] === "general");
$("#set-security [type=submit]").click();
let dlg = await until(() => $("dialog[open]"), "the question");
out.ask = { title: text($(".dialog__title", dlg)), body: text($(".dialog__text", dlg)) };
$('[data-action="cancel"]', dlg).click();
await until(() => !$("dialog[open]"), "the question to close");
await sleep(300);
out.no = sent().length;
$("#set-security [type=submit]").click();
dlg = await until(() => $("dialog[open]"), "the question again");
$('[data-action="confirm"]', dlg).click();
await until(() => sent().length, "the save");
out.yes = sent();
""")
    assert page["ask"] == {"title": T("settings_security_code_tries_confirm_title"), "body": T("settings_security_code_tries_warn")}
    assert page["no"] == 0 and page["yes"] == [["general", {"security.code_tries": 0}]]


def test_the_connector_sign_in_rows_show_what_is_set_and_save_it(hub, tmp_path):
    cfg = config.load()
    cfg["security"] = {"passphrase_required": False, "login_tries": 3, "connector_days": 7}
    config.save(cfg)
    page = _drive_security(hub, tmp_path, r"""
const sec = grp(), names = ["security.login_tries", "security.connector_days"];
const box = sec.elements["security.passphrase_required"];
out.shown = [box.checked, ...names.map((n) => sec.elements[n].value)];
box.click();
type(sec, "security.login_tries", "10");
type(sec, "security.connector_days", "30");
const before = calls.length;
$("#set-security [type=submit]").click();
await until(() => calls.slice(before).some((c) => c[0] === "general"), "the save");
out.asked = !!$("dialog[open]");
out.saved = calls.slice(before).filter((c) => c[0] === "general");
""")
    assert page["shown"] == [False, "3", "7"]
    assert page["asked"] is False            # switching the passphrase on and counting tries lower nothing
    assert page["saved"] == [["general", {"security.passphrase_required": True, "security.login_tries": 10,
                                          "security.connector_days": 30}]]


@pytest.mark.parametrize("change,question,value", [
    ('sec.elements["security.passphrase_required"].click();', "passphrase_required",
     {"security.passphrase_required": False}),
    ('type(sec, "security.login_tries", "0");', "login_tries", {"security.login_tries": 0}),
])
def test_lowering_the_connector_sign_in_is_asked_first_and_no_saves_nothing(hub, tmp_path, change, question, value):
    page = _drive_security(hub, tmp_path, r"""
const sec = grp();
%s
const before = calls.length;
const sent = () => calls.slice(before).filter((c) => c[0] === "general");
$("#set-security [type=submit]").click();
let dlg = await until(() => $("dialog[open]"), "the question");
out.ask = { title: text($(".dialog__title", dlg)), body: text($(".dialog__text", dlg)) };
$('[data-action="cancel"]', dlg).click();
await until(() => !$("dialog[open]"), "the question to close");
await sleep(300);
out.no = sent().length;
$("#set-security [type=submit]").click();
dlg = await until(() => $("dialog[open]"), "the question again");
$('[data-action="confirm"]', dlg).click();
await until(() => sent().length, "the save");
out.yes = sent();
""" % change)
    assert page["ask"] == {"title": T(f"settings_security_{question}_confirm_title"),
                           "body": T(f"settings_security_{question}_warn")}
    assert page["no"] == 0 and page["yes"] == [["general", value]]


def test_the_connector_sign_in_rows_are_not_there_with_web_access_off(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
plan.web = false; plan.remote = true;
await redraw();
out.rows = rows();
""")
    assert "passphrase" in page["rows"]      # the group is there, for remote access
    assert not {"passphrase_required", "login_tries", "connector_days", "public_changes"} & set(page["rows"])


def test_the_setup_code_switch_takes_the_code_to_go_off_and_every_window_follows(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const box = () => $('#set-security [data-row="require_code"] input[role="switch"]');
const chip = () => $(".chip--lock");
const unused = () => [...document.querySelectorAll("#set-security .settings__sec-unused")].filter((l) => !l.hidden).length;
const send = async (body) => (await realFetch("/setup/api/settings/general", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).status;
const nextRead = async () => setState(await (await realFetch("/setup/api/state")).json());
out.start = [box().checked, chip().hidden, unused()];
box().click();
let dlg = await until(() => $("dialog[open]"), "the question");
out.ask = text($(".dialog__text", dlg));
$('[data-action="cancel"]', dlg).click();
await until(() => !$("dialog[open]"), "the question to close");
await sleep(200);
out.no = box().checked;
box().click();
dlg = await until(() => $("dialog[open]"), "the question again");
$('input[name="code"]', dlg).value = "__CODE__";
$('[data-action="confirm"]', dlg).click();
await until(() => !$("dialog[open]"), "the save");
await sleep(200);
out.off = [box().checked, chip().hidden, unused()];
location.hash = "#devices";
await until(() => document.body.innerText.includes(SW.t("settings_security_require_code_unused")), "the trusted card");
location.hash = "#settings/security";
await redraw();
out.redrawn = [box().checked, chip().hidden, unused()];
out.on = await send({ key: "security.require_code", value: true });
await nextRead();
out.followsOn = chip().hidden;
out.again = await send({ key: "security.require_code", value: false, code: "__CODE__" });
await nextRead();
out.followsOff = chip().hidden;
await redraw();
box().click();
await until(() => !chip().hidden, "the lock to come back");
await sleep(200);
out.back = [box().checked, unused(), !!$("dialog[open]")];
out.note = text($("#set-security .settings__sec-note"));
plan.byPolicy = true;
await redraw();
out.policy = [!!box(), text($('#set-security [data-row="require_code"]'))];
""")
    assert page["start"] == [True, False, 0]
    assert page["ask"] == T("settings_security_require_code_warn") and page["no"] is True
    assert page["off"] == [False, True, 3] and page["redrawn"] == [False, True, 3]
    assert (page["on"], page["followsOn"], page["again"], page["followsOff"]) == (200, False, 200, True)
    assert page["back"] == [True, 0, False]
    assert page["note"] == T("settings_security_require_code_on_note", command="spoolwarden")
    assert page["policy"][0] is False and T("settings_security_require_code_policy") in page["policy"][1]


def test_the_turn_off_question_names_outside_only_for_a_range_that_is_not_private(hub, tmp_path):
    page = _drive_security(hub, tmp_path, r"""
const ask = async () => {
  await redraw();
  $('#set-security [data-row="require_code"] input[role="switch"]').click();
  const dlg = await until(() => $("dialog[open]"), "the question");
  const said = text($(".dialog__text", dlg));
  $('[data-action="cancel"]', dlg).click();
  await until(() => !$("dialog[open]"), "the question to close");
  return said;
};
plan.remote = true;
out.remote = await ask();
plan.lanPublic = true;
out.open = await ask();
""")
    warn = T("settings_security_require_code_warn")
    assert page["remote"] == warn
    assert page["open"] == warn + " " + T("settings_security_require_code_warn_open")


@pytest.mark.parametrize("action,on", [("all", True), ("off", False)])
def test_an_answer_to_printers_only_redraws_the_row(hub, tmp_path, action, on):
    page = _drive_security(hub, tmp_path, r"""
const row = () => $('#set-security [data-row="public_changes"]');
const press = () => $('#set-security [data-action="public-changes-__ACTION__"]');
out.before = !!press();
press().click();
await until(() => !press() && row().querySelector('[name="web.public_changes"]'), "the switch to replace the two buttons");
out.checked = row().querySelector('[name="web.public_changes"]').checked;
out.sent = calls.filter((c) => c[0] === "general").map((c) => c[1]);
""".replace("__ACTION__", action), before='plan.publicFlags = { "web.printer_changes": true, "web.public_changes": false };')
    assert page["before"] is True and page["checked"] is on
    assert page["sent"] == [{"web.public_changes": on}]
