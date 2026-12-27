// Settings groups: Network, Security, and Filament Catalog.
import { h, api, S, needCode, coded, theCode, say, working, hubText, boxFor, lostAnswer } from "./setup_core.js";
import { destroy } from "./setup_form_kit.js";
import { followApply } from "./setup_tabs.js";
import { devWhenOpen } from "./setup_devices_ui.js";
import { loadTrust } from "./setup_trust.js";
import {
  setSeen, sbox, offNote, heading, plainField, requiredField, codeBlock,
  setGroup, setRefusal, sender, wireGroup, settingAct, runJob, callLoadGroup, callPaintList,
} from "./setup_settings_ui.js";
import { setT } from "./setup_settings_general.js";

const SW = globalThis.SW;

const PORT_NOTE_MS = 120000;      // how long the last word about a port change is shown again when the Network group is drawn again

// The wait outlives the Network group that started it: `_box` is the result box of the group in the page now and `_note`
// the last word said, { parts, kind, at }, which a Network group drawn after the user came back says again.
function waitNewPort(newPort, box, jobId) {
  if (waitNewPort._stop) waitNewPort._stop();
  waitNewPort._note = null;
  waitNewPort._box = box;
  const tell = (parts, kind) => {
    waitNewPort._note = { parts, kind, at: Date.now() };
    if (waitNewPort._box && waitNewPort._box.isConnected !== false) say(waitNewPort._box, parts, kind);
  };
  const next = new URL("/setup#settings/network", location.origin);
  next.port = newPort;
  let warning;
  const warn = (key) => {
    // Keep the link focused while the old listener is unreachable.
    if (warning === key) return;
    warning = key;
    const link = h("a", { href: next.href, rel: "noreferrer noopener",
      textContent: SW.t("port_unverified_link", { address: next.href }) });
    tell([SW.t(key), " ", link], "warn");
  };
  if (typeof jobId !== "string" || !/^[a-f0-9]{32}$/.test(jobId)) {
    warn("common_wait_hub_back");
    return;
  }
  tell([SW.t("port_moving", { port: newPort }), " ", next.href], "run");
  followApply(true, { job_run: { name: "port_change", run: jobId } });
  const expires = Date.now() + 90000;
  let timer = 0, stopped = false;
  const stop = () => {
    stopped = true;
    clearTimeout(timer);
    if (waitNewPort._stop === stop) waitNewPort._stop = null;
  };
  waitNewPort._stop = stop;
  const expired = () => {
    if (stopped) { stop(); return true; }      // leaving the Network group does not end the wait: the page follows the move from any section
    if (Date.now() < expires) return false;
    stop();
    warn("common_wait_hub_back");
    return true;
  };
  const poll = async () => {
    if (expired()) return;
    try {
      const job = await api(`job?job_id=${jobId}`);
      if (expired()) return;
      if (job.name === "port_change" && job.job_id === jobId && job.running === false) {
        stop();
        if (job.lost || job.exit == null) warn("common_wait_hub_back");
        else if (job.exit !== 0) tell(SW.t("job_failed", { title: SW.t("job_title_port_change") }), false);
        else if (job.lost !== false || job.ready_port !== newPort) warn("common_wait_hub_back");
        else if (next.origin !== location.origin) location.replace(next.href);
        else tell(SW.t("port_done", { port: newPort, address: next.href }), true);
        return;
      }
    } catch {
      if (expired()) return;
      warn("job_lost_touch");
    }
    timer = setTimeout(poll, 1000);
  };
  poll();
}

function openPortDialog(curPort, remoteOn, opener, portBox) {
  const portField = SW.field({ row: true, mono: true, cls: "settings__port-field", name: "port", label: SW.t("port_dialog_field"), value: String(curPort),
    hint: setT("settings_network_port_hint"), attrs: { inputmode: "numeric" },
    check: (x) => {
      const s = x.trim();
      if (!s) return setT("settings_network_port_empty");
      if (!/^\d+$/.test(s)) return SW.t("port_error_not_a_number", { text: s });
      const n = Number(s);
      if (n !== 443 && (n < 1024 || n > 65535)) return SW.t("port_error_range_change", { port: n });
      return n === 443 && remoteOn ? SW.t("port_remote_on_443") : null;
    } });
  portField._control.oninput = () => {
    const h2 = portField.closest("dialog")?.querySelector(".dialog__title"), raw = portField._control.value.trim();
    if (h2) h2.textContent = SW.t("port_dialog_title", { port: /^\d+$/.test(raw) ? raw : curPort });
  };
  return SW.ask({ kind: "entry", title: SW.t("port_dialog_title", { port: curPort }), text: SW.t("port_dialog_body"), fields: [portField], confirm: SW.t("port_change"), opener,
    run: async ([port], { result }) => {
      let r = null;
      await needCode(async () => {
        const requested = Number(port.trim());
        try {
          r = await api("settings/port", { port: requested, code: theCode() });
          if (r.port !== requested) r = { job: "port_change", port: requested };
        } catch (e) {
          if (e.locked) throw e;
          if (e.unreachable || e.timeout) r = { job: "port_change", port: requested };
          else if (e.data?.field === "port") {
            SW.fieldError(portField, hubText(e.message));
            portField._control.focus();
          } else SW.result(result, "bad", hubText(e.message));
        }
      });
      return r || false;
    } }).then((r) => { if (r?.job === "port_change") waitNewPort(r.port, portBox, r.job_id); return r; });
}

function remoteBlock(g) {
  if (!g.remote_on) return h("p", { class: "muted" }, SW.t("settings_network_remote_off"));
  const box = sbox(), rules = h("div");
  return h("div", { class: "settings__remote" }, h("p", { class: "muted", textContent: SW.t("settings_network_remote_text") }),
    h("div", { class: "actions" },
      SW.btn(SW.t("settings_network_firewall"), { action: "firewall", run: () => settingAct(box, "remote/firewall", {}, (r) => { SW.result(box, null); rules.replaceChildren(codeBlock(r.text, SW.t("settings_network_firewall"))); }) }),
      SW.btn(SW.t("settings_network_certificate"), { action: "certificate", run: (e) => runJob(box, "remote_issue", { kind: "confirm", title: SW.t("settings_certificate_title"),
        text: SW.t("settings_certificate_body"), confirm: SW.t("settings_network_certificate"), opener: e.currentTarget }) })), box, rules);
}

export function groupNetwork({ g }) {
  const web = !!g.web_on, curPort = Number(g.port) || 8710, portBox = sbox();
  waitNewPort._box = portBox;
  const note = waitNewPort._note;
  if (note && Date.now() - note.at < PORT_NOTE_MS) say(portBox, note.parts, note.kind);      // a move that went on while the group was away
  const fields = [
    plainField({ name: "web.public_url", mono: true, label: SW.t("settings_network_public"), value: S.web.public_url || "", placeholder: SW.t("settings_network_public_placeholder"), hint: SW.t(web ? "settings_network_public_hint" : "settings_network_public_hint_off"), effect: "applies" }),
    plainField({ name: "station.url", mono: true, label: SW.t("settings_network_station"), value: S.station.url || "", placeholder: SW.t("settings_network_station_placeholder"), hint: SW.t("settings_network_station_hint"), effect: "applies" }),
    h("div", { class: "settings__port-row" }, h("span", { class: "field__label", textContent: SW.t("port_row_label") }), h("span", { class: "mono settings__port-val", textContent: String(curPort) }),
      SW.btn(SW.t("port_change"), { action: "change-port", run: (e) => openPortDialog(curPort, !!g.remote_on, e.currentTarget, portBox) })),
    portBox, heading("settings_network_remote"), remoteBlock(g),
  ];
  const el = setGroup("network", { desc: SW.t("settings_network_desc"), save: SW.t("settings_network_save"), body: fields });
  const one = (key) => async (value) => { let r; try { r = await api("settings", { key, value: value.trim(), code: theCode() }); } catch (e) { throw setRefusal(el, Object.assign(e, { data: { ...(e.data || {}), field: key } })); } return { applies: true, job_run: r.job_run }; };
  const o = { send: null };
  o.send = sender(() => el, () => o.group, { "web.public_url": one("web.public_url"), "station.url": one("station.url") });
  wireGroup(el, "network", o);
  return el;
}

const secRow = (el, id) => { el.dataset.row = id; return el; };
const SEC_ALWAYS = ["settings_security_always_origin", "settings_security_always_signatures", "settings_security_always_certs", "settings_security_always_tokens",
  "settings_security_always_pace", "settings_security_always_connector", "settings_security_always_files", "settings_security_always_pairing", "settings_security_always_restore",
  "settings_security_always_secrets", "settings_security_always_audit", "settings_security_always_sandbox", "settings_security_always_headers"];
const secEnterpriseOn = () => !!(S.modules && S.modules.some((m) => m.name === "enterprise" && m.on));

let codeOnNote = false;     // the setup code was turned on again here: the note about a new code stays for this page

// the lines under what has no effect while the setup code is off
const secUnused = (off) => h("p", { class: "muted settings__sec-unused", hidden: !off, textContent: SW.t("settings_security_require_code_unused") });

// Turning it off takes the typed setup code, also on an unlocked or trusted computer.
function askCodeOff(g, opener) {
  const code = SW.field({ type: "secret", name: "code", label: SW.t("unlock_field_label"), hint: SW.t("unlock_field_hint"), short: true, mono: true, attrs: { inputmode: "numeric" } });
  const open = g.lan_public;     // a home range that is not private: the page is reached from outside too
  return SW.ask({ kind: "entry", title: SW.t("settings_security_require_code_confirm_title"),
    text: [SW.t("settings_security_require_code_warn"), open ? " " + SW.t("settings_security_require_code_warn_open") : ""].join(""),
    fields: [code], confirm: SW.t("common_turn_off"), style: "btn--danger btn--solid", opener,
    run: async () => {
      const digits = code._control.value.replace(/\D/g, "");
      const no = (text) => { SW.fieldError(code, text); code._control.focus(); return false; };
      if (!digits) return no(SW.t("unlock_error_empty"));
      try { await api("settings/general", { key: "security.require_code", value: false, code: digits }); } catch (e) { return no(hubText(e.message)); }
      return true;
    } });
}

function secRequireCode(g, lines) {
  if (g.code_by_policy) {
    return h("p", { class: "settings__sec-line" }, h("span", { class: "field__label", textContent: SW.t("settings_security_require_code_label") }), " ",
      h("span", { textContent: SW.t("settings_security_require_code_policy") }), " ", h("a", { href: "#enterprise", textContent: SW.t("settings_security_enterprise_open") }));
  }
  const row = SW.toggle({ label: SW.t("settings_security_require_code_label"), hint: SW.t("settings_security_require_code_explain"), checked: g.values["security.require_code"] !== false });
  const input = row._control, res = row._result;
  const note = h("p", { class: "settings__sec-note", hidden: !codeOnNote, textContent: SW.t("settings_security_require_code_on_note") });
  const show = (on) => {
    input.checked = on; input._paint();
    codeOnNote = on;
    note.hidden = !on;
    for (const line of lines) line.hidden = on;
    g.values["security.require_code"] = on;
    if (S) S.code_asked = on;
    SW.setCodeOff(!on);
  };
  input.addEventListener("change", async () => {
    const on = input.checked;
    input._paint();
    if (!on) {
      if (await askCodeOff(g, input)) { show(false); SW.result(res, "ok", SW.t("settings_security_require_code_off_done")); }
      else { input.checked = true; input._paint(); }
      return;
    }
    input.setAttribute("aria-busy", "true");
    SW.result(res, "run", SW.t("common_saving"));
    try {
      await api("settings/general", { key: "security.require_code", value: true });
      show(true);
      SW.result(res, "ok", SW.t("settings_security_require_code_on_done"));
    } catch (e) { input.checked = false; input._paint(); SW.result(res, "bad", hubText(e.message)); }
    input.removeAttribute("aria-busy");
  });
  row.append(note);
  return row;
}

// Enterprise policy decides the switch: the row says so and shows no switch
function secTrustGoverned() {
  return h("div", { class: "settings__sec-info" },
    h("p", { class: "settings__sec-line" }, h("span", { class: "field__label", textContent: SW.t("settings_security_trusted_label") }), " ", h("span", { textContent: SW.t("settings_security_governed") })),
    h("p", { class: "muted", textContent: SW.t("settings_security_trusted_row_explain") }),
    h("p", {}, h("a", { href: "#enterprise", textContent: SW.t("settings_security_enterprise_open") })));
}

function secTrust(trust) {
  if (trust.governed) return secTrustGoverned();
  return SW.toggle({ label: SW.t("settings_security_trusted_label"), hint: SW.t("settings_security_trusted_explain", { count: trust.days }), checked: !!trust.enabled,
    confirm: (on) => (on ? null : { ...destroy("devices_off_title", "devices_off_body", "common_turn_off") }),
    apply: async (on) => {
      try { await api("trust/enabled", { enabled: on, code: theCode() }); } catch (e) {
        if (e.status === 409) { loadTrust(); callLoadGroup("security", { quiet: true }); }      // sign-in was switched on since the group was read
        throw new SW.HubError({ message: e.message, locked: e.locked });
      }
      await loadTrust(); setSeen.tr = { ...(setSeen.tr || {}), enabled: on }; callPaintList();
      return SW.t(on ? "devices_trusted_on_done" : "devices_trusted_off_done");
    } });
}

function secPassphrase() {
  const one = SW.field({ row: true, type: "secret", name: "passphrase", label: SW.t("settings_passphrase_new"), hint: SW.t("settings_passphrase_new_hint"),
    attrs: { autocomplete: "new-password", minlength: "12", "aria-required": "false" }, check: (x) => (!x || x.length >= 12 ? null : SW.t("settings_passphrase_new_error", { count: x.length })) });
  const two = SW.field({ row: true, type: "secret", name: "again", label: SW.t("settings_passphrase_again"), attrs: { autocomplete: "new-password", "aria-required": "false" },
    check: (x) => (x === one._control.value ? null : SW.t("field_error_passphrase_mismatch")) });
  const row = secRow(h("div", { class: "settings__sec-pass" },
    h("p", { class: "settings__sec-line" }, h("span", { class: "field__label", textContent: SW.t("settings_security_passphrase_label") }), " ", SW.status(S.passphrase.set ? "set" : "not_set", { small: true })),
    h("p", { class: "muted", textContent: SW.t("settings_security_passphrase_explain") }),
    S.passphrase.web ? null : h("p", {}, SW.status("note", { small: true }), " ", SW.t("settings_passphrase_web_off")), one, two), "passphrase");
  return { row };
}

function secBackup() {
  const state = h("span", {}), line = secRow(h("div", { class: "settings__sec-info" },
    h("p", { class: "settings__sec-line" }, h("span", { class: "field__label", textContent: SW.t("settings_security_backup_password_label") }), " ", state),
    h("p", { class: "muted", textContent: SW.t("settings_security_backup_password_explain") }),
    h("p", {}, h("a", { href: "#settings/backups", textContent: SW.t("storage_use_where_backups") }))), "backup_password");
  const read = async (open) => {
    if (!open) { state.replaceChildren(h("span", { class: "muted", textContent: SW.t("settings_security_backup_locked") })); line.dataset.read = "locked"; return; }
    let r = null;
    try { r = await api("backups/list", { code: theCode() }); } catch (e) { if (e.locked) throw e; }
    state.replaceChildren(r ? SW.status(r.password_set ? "ok" : "needs_look", { small: true, text: SW.t(r.password_set ? "settings_security_backup_on" : "settings_security_backup_off") })
      : h("span", { class: "muted", textContent: SW.t("settings_security_backup_unknown") }));
    line.dataset.read = r ? (r.password_set ? "on" : "off") : "error";
  };
  devWhenOpen(line, read);
  // for a group that keeps its unsaved edits and so is not drawn again: this line alone is read again
  line.refresh = () => read(SW.lock.state !== "locked").catch((e) => { if (!e.locked) throw e; SW.setLock("locked"); });
  return line;
}

function secUpdates() {
  const on = !!(S.modules && S.modules.some((m) => m.name === "updates" && m.on));
  return secRow(h("div", { class: "settings__sec-info" },
    h("p", { class: "settings__sec-line" }, h("span", { class: "field__label", textContent: SW.t("settings_security_auto_updates_label") }), " ", SW.status(on ? "on" : "off", { small: true })),
    h("p", { class: "muted", textContent: SW.t("settings_security_auto_updates_explain") }),
    h("p", {}, h("a", { href: "#features/updates", textContent: SW.t("common_go_to_features") }))), "auto_updates");
}

function secSchedule(v) {
  const names = { daily: SW.t("settings_security_update_schedule_daily"), weekly: SW.t("settings_security_update_schedule_weekly") };
  return secRow(plainField({ name: "updates.schedule", type: "select", label: SW.t("settings_security_update_schedule_label"), hint: SW.t("settings_security_update_schedule_explain"), value: v["updates.schedule"] || "daily", optional: false,
    options: Object.entries(names).map(([value, label]) => ({ value, label })) }), "update_schedule");
}

// a number typed as text goes as a number; anything else goes as typed, and the Hub refuses it
const secWhole = (x) => (/^\s*\d+\s*$/.test(x) ? Number(x) : x);

function secNumber(v, key, label, explain, min, max) {
  return plainField({ name: key, type: "number", mono: true, label: SW.t(label), value: String(v[key] == null ? "" : v[key]), hint: SW.t(explain), attrs: { min, max, inputmode: "numeric" } });
}

const secApplies = (el) => { el._control.dataset.effect = "applies"; return el; };     // a switch the apply job puts into effect
// A new setup code in two steps: the Hub offers one and changes nothing, "Use this code" takes it into use. A browser that
// holds no typed code (a trusted one) is asked for the current code first: a trusted computer cannot make a code.
// An earlier yes covered printers only: no tick box, so that saving the page changes neither flag.
function secPrintersOnly() {
  const box = boxFor("public_changes");
  const set = (on) => () => coded(box, async () => {
    SW.result(box, null);
    await api("settings/general", { values: { "web.public_changes": on }, code: theCode() });
    const saved = ["ok", SW.t("common_saved")];
    SW.result(box, ...saved);                    // stays when unsaved edits elsewhere in the group hold the redraw
    callLoadGroup("security", { quiet: true, fresh: true, result: saved });
  });
  const button = (key, on) => h("button", { class: "btn", type: "button", "data-action": "public-changes-" + (on ? "all" : "off"), textContent: SW.t(key), on: { click: set(on) } });
  return h("div", { class: "settings__sec-info" },
    h("p", { class: "settings__sec-line" }, h("span", { class: "field__label", textContent: SW.t("settings_security_public_changes_label") }), " ", h("span", { textContent: SW.t("settings_security_public_printers_only") })),
    h("p", { class: "muted", textContent: SW.t("settings_security_public_printers_only_explain") }),
    h("div", { class: "row" }, button("settings_security_public_allow_all", true), button("common_turn_off", false)),
    box);
}

function secNewCode() {
  const box = boxFor("setup_code_new");
  const run = () => coded(box, async () => {
    SW.result(box, null);
    let code = theCode();
    // The typed code is tried while its dialog is open: a refusal stays at the field, as in unlock(). Left to the guard, it
    // would open the unlock dialog over a trusted computer.
    const current = code ? null : SW.field({ type: "secret", name: "current", label: SW.t("settings_security_new_code_current"), attrs: { autocomplete: "off" } });
    const offer = !current ? await api("setup-code/new", { code }) : await SW.ask({ kind: "entry", title: SW.t("settings_security_new_code_label"),
      confirm: SW.t("settings_security_new_code_label"), fields: [current],
      run: async ([typed]) => {
        code = typed.trim();
        SW.fieldError(current, null);
        try { return await api("setup-code/new", { code }); } catch (e) {
          const d = e.data || {}, at = d.retry_at && !d.tries_left ? d.retry_at.slice(11) : "";
          SW.fieldError(current, at ? SW.t("unlock_error_lockout", { time: at }) : d.tries_left != null ? SW.t("unlock_error_tries", { count: d.tries_left }) : hubText(e.message));
          current._control.focus();
          return false;
        }
      } });
    if (!offer) return;
    await showNewCode(box, code, offer);
  });
  return secRow(h("div", { class: "settings__sec-info" },
    h("p", { class: "muted", textContent: SW.t("settings_security_new_code_explain") }),
    h("div", { class: "row" }, SW.btn(SW.t("settings_security_new_code_label"), { action: "new-setup-code", run })), box), "setup_code_new");
}

// The code is on the page only while this dialog is open: Cancel, Escape, the lock and leaving the group close and remove it.
async function showNewCode(box, code, offer) {
  let dlg = null, lost = false;
  const leave = () => { if (dlg && dlg.open) dlg.close(); };
  const locked = () => { if (SW.lock.state === "locked") leave(); };
  globalThis.addEventListener("hashchange", leave);
  document.addEventListener("sw:lock", locked);
  const shown = h("pre", { class: "code__text", "data-new-code": "", textContent: offer.new });
  const used = await SW.ask({ kind: "destructive", style: "btn--primary", title: SW.t("settings_security_new_code_title"),
    text: SW.t("settings_security_new_code_warn"), body: shown, confirm: SW.t("settings_security_new_code_confirm"),
    open: (el, opener) => { dlg = el; SW.openModal(el, opener); },
    run: async () => {
      try { await api("setup-code/use", { code, new: offer.new, expires: offer.expires, proof: offer.proof }); } catch (e) {
        if (!lostAnswer(e) && !(e.status >= 500)) throw e;
        lost = true;
        throw new SW.HubError({ message: SW.t("settings_security_new_code_lost") });
      }
    } });
  globalThis.removeEventListener("hashchange", leave);
  document.removeEventListener("sw:lock", locked);
  // After a lost answer the held code may be the dead one: drop it, so that the next change asks and spends no try on it.
  if (!used) { if (lost && SW.lock.state === "unlocked") SW.setLock("locked"); return; }
  if (SW.lock.state === "unlocked") SW.setLock("unlocked", { code: offer.new });
  say(box, [SW.t("settings_security_new_code_done"), " ", h("a", { href: "#devices", textContent: SW.t("settings_security_trusted_see") })], true);
}

const IDLE_KEY = "security.device_idle_days";   // days without use after which a paired device is removed; 0 is off
const idleOk = (days) => days === 0 || (days >= 7 && days <= 730);

function secIdle(v) {
  return secRow(requiredField({ name: IDLE_KEY, type: "number", mono: true, label: SW.t("settings_security_device_idle_days_label"), hint: SW.t("settings_security_device_idle_days_explain"), value: String(v[IDLE_KEY] || 0),
    check: (s) => (/^\d+$/.test(s.trim()) && idleOk(+s) ? null : SW.t("settings_security_device_idle_days_error")) }), "device_idle_days");
}

export function groupSecurity({ g, trust }) {
  const off = !g.code_by_policy && g.values["security.require_code"] === false, unused = [secUnused(off), secUnused(off), secUnused(off)];
  const held = !!g.private_only_held || secEnterpriseOn();     // Enterprise keeps "private addresses only" on
  const v = g.values, cidrs = (x) => x.split(/[\s,]+/).filter(Boolean), body = [
    heading("settings_security_changes"),
    secRow(secRequireCode(g, unused), "require_code"),
    secRow(secNumber(v, "security.code_tries", "settings_security_code_tries_label", "settings_security_code_tries_explain", "0", "20"), "code_tries"),
    unused[0],
    secRow(trust ? secTrust(trust) : h("p", { class: "muted", textContent: SW.t("settings_security_trusted_unknown") }), "trusted"),
    unused[1],
    h("p", {}, h("a", { href: "#devices", textContent: SW.t("settings_security_trusted_see") })),
    secRow(secNumber(v, "trusted.days", "settings_security_trusted_days_label", "settings_security_trusted_days_explain", "1", "365"), "trusted_days"),
    unused[2],
    secNewCode(),
    heading("settings_security_reach"),
    secRow(plainField({ name: "web.lan", mono: true, label: SW.t("settings_security_lan_label"), value: (v["web.lan"] || []).join(" "), placeholder: SW.t("settings_network_lan_placeholder"), hint: SW.t("settings_security_lan_explain"), effect: "applies" }), "lan"),
    secRow(plainField({ name: "setup.hosts", mono: true, label: SW.t("settings_security_hosts_label"), value: (v["setup.hosts"] || []).join(" "), placeholder: SW.t("settings_network_hosts_placeholder"), hint: SW.t("settings_security_hosts_explain") }), "hosts"),
    secRow(secApplies(SW.check({ name: "security.private_only", label: SW.t("settings_security_private_only_label"), desc: held ? `${SW.t("settings_security_private_only_explain")} ${SW.t("settings_security_private_only_enterprise")}` : SW.t("settings_security_private_only_explain"), checked: held || v["security.private_only"] !== false, disabled: held })), "private_only"),
    secRow(secApplies(SW.check({ name: "security.mdns", label: SW.t("settings_security_mdns_label"), desc: SW.t("settings_security_mdns_explain"), checked: v["security.mdns"] !== false })), "mdns"),
    heading("devices_paired_title"), secRow(h("p", {}, h("a", { href: "#devices", textContent: SW.t("settings_security_devices_see") })), "devices_link"), secIdle(v),
  ];
  let pass = null;
  if (g.web_on || g.remote_on) {
    body.push(heading("settings_security_web"));
    if (g.web_on) body.push(secRow(v["web.printer_changes"] === true && v["web.public_changes"] !== true ? secPrintersOnly()
      : SW.check({ name: "web.public_changes", label: SW.t("settings_security_public_changes_label"), desc: SW.t("settings_security_public_changes_explain"), checked: v["web.public_changes"] === true }), "public_changes"));
    if (g.web_on) body.push(secRow(SW.check({ name: "web.push", label: SW.t("settings_security_push_label"), desc: SW.t("settings_security_push_explain"), checked: v["web.push"] === true }), "push"));
    if (g.web_on) body.push(
      secRow(SW.check({ name: "security.passphrase_required", label: SW.t("settings_security_passphrase_required_label"), desc: SW.t("settings_security_passphrase_required_explain"), checked: v["security.passphrase_required"] !== false }), "passphrase_required"),
      secRow(secNumber(v, "security.login_tries", "settings_security_login_tries_label", "settings_security_login_tries_explain", "0", "20"), "login_tries"),
      secRow(secNumber(v, "security.connector_days", "settings_security_connector_days_label", "settings_security_connector_days_explain", "1", "365"), "connector_days"));
    pass = secPassphrase(); body.push(pass.row);
  }
  body.push(heading("settings_security_backups"), secBackup(), secUpdates());
  if (S.modules && S.modules.some((m) => m.name === "updates" && m.on)) body.push(secSchedule(v));
  body.push(
    h("details", { class: "settings__sec-always" }, h("summary", { textContent: SW.t("settings_security_always") }), h("p", { class: "muted", textContent: SW.t("settings_security_always_hint") }),
      h("ul", { class: "settings__lines" }, SEC_ALWAYS.map((k) => h("li", { "data-key": k, "data-row": k.replace(/^settings_security_/, ""), textContent: SW.t(k) })))));
  if (secEnterpriseOn()) body.push(secRow(h("p", { class: "settings__sec-line" }, h("span", { textContent: SW.t("settings_security_enterprise") }), " ", h("a", { href: "#enterprise", textContent: SW.t("settings_security_enterprise_open") })), "enterprise"));
  const el = setGroup("security", { desc: SW.t("settings_security_desc"), save: SW.t("settings_security_save"), body });
  const own = pass ? { passphrase: async (value) => { try { await api("passphrase", { passphrase: value, code: theCode() }); } catch (e) { throw setRefusal(el, Object.assign(e, { data: { ...(e.data || {}), field: "passphrase" } })); } return {}; }, again: async () => ({}) } : {};
  const o = { send: null };
  const send = sender(() => el, () => o.group, own, { "setup.hosts": cidrs, "web.lan": cidrs, "security.code_tries": secWhole, "trusted.days": secWhole,
    "security.login_tries": secWhole, "security.connector_days": secWhole, [IDLE_KEY]: Number });
  o.send = async (key, value) => {
    const reply = await send(key, value);
    if (key === "trusted.days") await loadTrust();      // the unlock dialog names the days, and fewer can end this browser's trust
    return reply;
  };
  o.send.reset = send.reset;
  const askIdle = async (keys) => {          // turning it on or making it shorter removes pairings
    const was = v[IDLE_KEY] || 0, days = keys.includes(IDLE_KEY) ? +el.elements[IDLE_KEY].value : 0;
    return !(days && idleOk(days) && (!was || days < was))
      || !!(await SW.ask({ kind: "confirm", title: SW.t("settings_security_device_idle_days_confirm_title"), text: SW.t("settings_security_device_idle_days_warn"), confirm: SW.t(was ? "common_save" : "features_turn_on") }));
  };
  o.before = async (keys) => {
    if (!(await askIdle(keys))) return false;
    if (keys.includes("security.code_tries") && secWhole(el.elements["security.code_tries"].value) === 0      // no limit for one address
      && !(await SW.ask({ kind: "confirm", title: SW.t("settings_security_code_tries_confirm_title"), text: SW.t("settings_security_code_tries_warn"), confirm: SW.t("common_turn_off") }))) return false;
    if (keys.includes("security.passphrase_required") && !el.elements["security.passphrase_required"].checked
      && !(await SW.ask({ kind: "confirm", title: SW.t("settings_security_passphrase_required_confirm_title"), text: SW.t("settings_security_passphrase_required_warn"), confirm: SW.t("common_turn_off") }))) return false;
    if (keys.includes("security.login_tries") && secWhole(el.elements["security.login_tries"].value) === 0      // no limit on guesses
      && !(await SW.ask({ kind: "confirm", title: SW.t("settings_security_login_tries_confirm_title"), text: SW.t("settings_security_login_tries_warn"), confirm: SW.t("common_turn_off") }))) return false;
    // turning alerts on, or "private addresses only" off, lowers protection: one question for both
    const push = keys.includes("web.push") && el.elements["web.push"].checked;
    const open = keys.includes("security.private_only") && !el.elements["security.private_only"].checked;
    if (!push && !open) return true;
    const q = !open ? { title: SW.t("settings_security_push_confirm_title"), text: SW.t("settings_security_push_explain"), confirm: SW.t("features_turn_on") }
      : { title: SW.t("settings_security_private_only_confirm_title"), text: SW.t("settings_security_private_only_warn"), confirm: SW.t("common_turn_off") };
    if (open && push) Object.assign(q, { text: `${q.text} ${SW.t("settings_security_push_label")}: ${SW.t("settings_security_push_explain")}`, confirm: SW.t("settings_security_save") });
    return !!(await SW.ask({ kind: "confirm", ...q }));
  };
  wireGroup(el, "security", o);
  return el;
}

function openCustomEntriesDialog(opener, onChanged) {
  const id = SW.uid("cat-entries"), body = h("div", { class: "settings__cat-dialog-body" }), res = h("p", { class: "result result--block dialog__result", role: "status" });
  const close = () => dlg.close(), closeBtn = SW.btn(SW.t("common_close"), { cls: "btn--primary", action: "close", run: close });
  const dlg = h("dialog", { class: "dialog dialog--wide", "aria-labelledby": id + "-title" }, h("form", { class: "dialog__form", method: "dialog", novalidate: true },
    h("div", { class: "dialog__head" }, h("h2", { class: "dialog__title", id: id + "-title", textContent: setT("settings_catalog_entries_title") }), SW.iconBtn("close", SW.t("common_close"), { action: "close", run: close })),
    h("div", { class: "dialog__body" }, res, body), h("div", { class: "dialog__foot" }, closeBtn)));
  SW.modal(dlg, { temp: true }); SW.openModal(dlg, opener);
  const loadList = async () => {
    body.replaceChildren(h("p", { class: "muted", textContent: SW.t("common_loading_thing", { thing: setT("settings_catalog_entries_title") }) }));
    let data;
    try { data = await api("library/local"); } catch (e) { body.replaceChildren(SW.errorState({ title: setT("settings_catalog_entries_title"), text: hubText(e.message || setT("settings_catalog_entries_error")), level: 3, onTry: loadList })); return; }
    const entries = Array.isArray(data && data.entries) ? data.entries : [];
    if (!entries.length) { body.replaceChildren(h("p", { class: "muted", textContent: setT("settings_catalog_entries_empty") })); return; }
    body.replaceChildren(h("table", { class: "tbl settings__cat-table" },
      h("thead", {}, h("tr", {}, h("th", { scope: "col", textContent: SW.t("common_field_brand") }), h("th", { scope: "col", textContent: SW.t("common_field_name") }), h("th", { scope: "col", textContent: SW.t("common_field_material") }), h("th", { scope: "col", textContent: setT("settings_catalog_col_added") }), h("th", { scope: "col", textContent: SW.t("common_actions") }))),
      h("tbody", {}, ...entries.map((row, at) => h("tr", {}, h("td", { textContent: row.brand || "" }), h("td", { textContent: row.name || "" }), h("td", { textContent: row.material || "" }), h("td", { class: "mono", textContent: row.added || "" }),
        h("td", {}, SW.btn(SW.t("common_remove"), { cls: "btn--ghost btn--danger btn--small", action: "remove-local-entry", run: async (ev) => {
          const ok = await SW.ask({ kind: "destructive", title: setT("settings_catalog_remove_title", { brand: row.brand || "", name: row.name || "" }), text: setT("settings_catalog_remove_body"), confirm: SW.t("common_remove"), opener: ev.currentTarget,
            run: async (_, { result }) => { let done = false; try { await needCode(async () => { await api(`library/local/${encodeURIComponent(row.id)}/remove`, { code: theCode() }); done = true; }); return done; } catch (e) { SW.result(result, "bad", hubText(e.message)); return false; } } });
          if (ok) { SW.result(res, "ok", setT("settings_catalog_removed")); if (typeof onChanged === "function") onChanged(); await loadList(); const left = body.querySelectorAll('[data-action="remove-local-entry"]'); (left[Math.min(at, left.length - 1)] || closeBtn).focus(); }
        } })))))));
  };
  loadList();
}

export function groupCatalog({ lib }) {
  const on = !!S.modules?.find((m) => m.name === "library")?.on, c = lib.last_check, badges = [];
  if (!on) { /* off */ } else if (lib.source === "none") badges.push(h("span", { class: "settings__badge", textContent: SW.t("settings_catalog_none") }));
  else if (c && !c.ok) badges.push(h("span", { class: "settings__badge" }, SW.status("needs_look", { small: true }), " " + SW.t("settings_catalog_failed")));
  else badges.push(SW.status("ok", { small: true }));
  if (!on) return setGroup("catalog", { desc: SW.t("settings_catalog_desc"), badges, body: [offNote("settings_catalog_off")] });
  const state = h("div", { class: "settings__state-lines" }), job = sbox(), entryBox = sbox();
  const paint = (l) => { const k = l.last_check; state.replaceChildren(...[h("p", { textContent: l.source === "none" ? SW.t("settings_catalog_none") : SW.t("settings_catalog_state", { version: l.version, source: l.source, count: l.local }) }), h("p", { class: k && !k.ok ? "" : "muted" }, k ? (k.ok ? SW.t("settings_catalog_check_ok", { at: k.at }) : SW.status("needs_look", { small: true, text: SW.t("settings_catalog_check_error", { at: k.at, error: k.error }) })) : SW.t("settings_catalog_check_never")), l.skipped && h("p", {}, SW.status("note", { small: true, text: l.skipped }))].filter(Boolean)); };
  paint(lib);
  const reloadLib = () => api("library").then((fresh) => { setSeen.lib = fresh; paint(fresh); callPaintList(); }, () => {});
  const materials = Array.isArray(lib.materials) ? lib.materials : [];
  const brandField = requiredField({ name: "brand", label: SW.t("common_field_brand"), attrs: { autocomplete: "off" } }), nameField = requiredField({ name: "name", label: SW.t("common_field_name"), attrs: { autocomplete: "off" } });
  const matField = requiredField({ name: "material", type: "select", label: SW.t("common_field_material"), value: "", optional: false,
    options: [{ value: "", label: setT("settings_catalog_choose_material") }, ...materials.map((m) => ({ value: m, label: m })), { value: "__other__", label: setT("settings_catalog_other") }] });
  const otherField = plainField({ name: "other_material", label: setT("settings_catalog_other_material"), attrs: { autocomplete: "off" } }); otherField.hidden = true;
  matField._control.addEventListener("change", () => { const isOther = matField._control.value === "__other__"; otherField.hidden = !isOther; SW.fieldError(matField, null); if (!isOther) { SW.fieldError(otherField, null); otherField._control.value = ""; } else otherField._control.focus(); });
  const fieldMap = { brand: brandField, name: nameField, material: matField, other_material: otherField,
    nozzle_min: plainField({ name: "nozzle_min", type: "number", mono: true, label: setT("settings_catalog_nozzle_min"), attrs: { step: "any" } }),
    nozzle_max: plainField({ name: "nozzle_max", type: "number", mono: true, label: setT("settings_catalog_nozzle_max"), attrs: { step: "any" } }),
    bed_min: plainField({ name: "bed_min", type: "number", mono: true, label: setT("settings_catalog_bed_min"), attrs: { step: "any" } }),
    bed_max: plainField({ name: "bed_max", type: "number", mono: true, label: setT("settings_catalog_bed_max"), attrs: { step: "any" } }),
    density: plainField({ name: "density", type: "number", decimal: true, mono: true, label: SW.t("common_field_density"), attrs: { step: "any" } }),
    max_volumetric_speed: plainField({ name: "max_volumetric_speed", type: "number", decimal: true, mono: true, label: setT("settings_catalog_mvs"), attrs: { step: "any" } }),
    bambu_parent: plainField({ name: "bambu_parent", label: SW.t("common_field_bambu_parent") }),
    notes: plainField({ name: "notes", type: "textarea", cls: "settings__cat-notes", label: SW.t("common_field_notes") }) };
  const moreKeys = new Set(["nozzle_min", "nozzle_max", "bed_min", "bed_max", "density", "max_volumetric_speed", "bambu_parent", "notes"]);
  const moreDetails = h("details", { class: "coll settings__cat-more" }, h("summary", { textContent: setT("settings_catalog_more") }), h("div", { class: "settings__cat-grid" }, ...[...moreKeys].map((k) => fieldMap[k])));
  for (const fld of Object.values(fieldMap)) fld._control.oninput = () => SW.fieldError(fld, null);
  const addBtn = SW.btn(SW.t("common_add"), { cls: "btn--primary", action: "add-entry" }); addBtn.type = "submit";
  const form = h("form", { class: "settings__cat-form", novalidate: true }, heading("settings_catalog_entry"), brandField, nameField, matField, otherField, moreDetails,
    h("div", { class: "actions" }, addBtn, SW.btn(setT("settings_catalog_see_entries"), { action: "see-entries", run: (e) => openCustomEntriesDialog(e.currentTarget, reloadLib) })), entryBox);
  form.addEventListener("submit", async (e) => {
    e.preventDefault(); for (const fld of Object.values(fieldMap)) SW.fieldError(fld, null); SW.result(entryBox, null);
    const brand = brandField._control.value.trim(), name = nameField._control.value.trim(), matRaw = matField._control.value, otherMat = otherField._control.value.trim();
    let firstBad = null;
    if (!brand) { SW.fieldError(brandField, setT("settings_catalog_error_brand")); firstBad = firstBad || brandField; }
    if (!name) { SW.fieldError(nameField, setT("settings_catalog_error_name")); firstBad = firstBad || nameField; }
    if (!matRaw) { SW.fieldError(matField, setT("settings_catalog_error_material")); firstBad = firstBad || matField; }
    if (matRaw === "__other__" && !otherMat) { SW.fieldError(otherField, setT("settings_catalog_error_other_material")); firstBad = firstBad || otherField; }
    if (firstBad) { firstBad._control.focus(); return; }
    const payload = { brand, name, material: matRaw === "__other__" ? otherMat : matRaw };
    for (const key of moreKeys) { const val = fieldMap[key]._control.value.trim(); if (val !== "") payload[key] = val; }
    addBtn.disabled = true; working(entryBox, SW.t("common_adding"));
    try {
      let added = false; await needCode(async () => { await api("library/local", { ...payload, code: theCode() }); added = true; });
      if (!added) { SW.result(entryBox, null); return; }
      for (const fld of Object.values(fieldMap)) fld._control.value = "";
      otherField.hidden = true; moreDetails.open = false; say(entryBox, setT("settings_catalog_added"), true); reloadLib();
    } catch (err) {
      const probs = err.data && Array.isArray(err.data.problems) ? err.data.problems : [];
      if (probs.length) {
        let focusFld = null;
        for (const p of probs) { const key = p.field === "material" && matField._control.value === "__other__" ? "other_material" : p.field, fld = fieldMap[key]; if (fld) { if (moreKeys.has(key)) moreDetails.open = true; SW.fieldError(fld, hubText(p.text)); if (!focusFld) focusFld = fld; } }
        if (focusFld) { SW.result(entryBox, null); focusFld._control.focus(); } else say(entryBox, hubText(err.message), false);
      } else say(entryBox, hubText(err.message), false);
    } finally { addBtn.disabled = false; }
  });
  return setGroup("catalog", { desc: SW.t("settings_catalog_desc"), badges, body: [state, h("div", { class: "actions" }, SW.btn(SW.t("settings_catalog_update"), { action: "update-catalog", run: () => runJob(job, "library_update") }),
    SW.btn(SW.t("settings_catalog_back"), { cls: "btn--ghost", action: "catalog-back", run: (e) => runJob(job, "library_rollback", { ...destroy("settings_catalog_back_title", "settings_catalog_back_body", "settings_catalog_back_confirm"), opener: e.currentTarget }) })), job, form] });
}
