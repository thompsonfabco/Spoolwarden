// The Settings section's Backups and restore group.
import { openScreen } from "./setup_inventory_screens.js";
import { h, api, S, hubError, needCode, coded, theCode, codeRead, say, working, secret, boxFor, hubText } from "./setup_core.js";
import { destroy } from "./setup_form_kit.js";
import { JOB_RESTART_LATE_MS, JOB_RESTART_POLL_MS, JOB_RESTART_SWITCH_MS } from "./shared/constants.js";
import { fmtDate, followApply } from "./setup_tabs.js";
import { SET_KEY, setGroup, sbox, badge, heading, whole, plainField, requiredField, megabytes, setRefusal, settingAct, confirmed, runJob, callLoadGroup } from "./setup_settings_ui.js";

const SW = globalThis.SW;

// Texts of the backup section that the catalogue does not hold yet (only opens it): the catalogue's own text wins once the key is there.
const BK_TEXT = {
  settings_backups_password_heading: "Backup password",
  settings_backups_password_none: "No backup password is set. New backups are not encrypted.",
  settings_backups_password_is_set: "A backup password is set. Every new backup is encrypted with it.",
  settings_backups_password_warning: "Write this password down. Without it these backups cannot be restored, and Spoolwarden cannot recover it.",
  settings_backups_password_set: "Set a backup password",
  settings_backups_password_change: "Change the backup password",
  settings_backups_password_remove: "Remove the backup password",
  settings_backups_password_new: "Backup password",
  settings_backups_password_new_change: "New backup password",
  settings_backups_password_hint: "At least 10 characters.",
  settings_backups_password_again: "Type it again",
  settings_backups_password_short: "Use at least 10 characters.",
  settings_backups_password_mismatch: "The two passwords do not match.",
  settings_backups_password_saved: "The backup password is set. New backups are encrypted.",
  settings_backups_password_removed: "The backup password is removed. New backups are plain; backups already made stay encrypted.",
  settings_backups_password_remove_title: "Remove the backup password?",
  settings_backups_password_remove_text: "New backups will not be encrypted. Backups already made stay encrypted, and you need their password to restore them.",
  settings_backups_encrypted: "Encrypted",
  settings_restore_password: "Password of this backup",
  settings_restore_password_hint: "This backup is encrypted, and the Hub's backup password does not open it.",
  settings_restore_password_need: "Enter the password of this backup.",
  settings_restore_wrong_password: "Wrong password, or the file is damaged. Nothing was changed.",
  settings_restore_summary_encrypted: "This backup is encrypted. Its contents are checked when the password is entered.",
  reader_setup_again: "Tag Readers set up for this Hub must be set up again."
};
const bkT = (key, vars) => { const v = SW.t(key, vars); return v !== key ? v : BK_TEXT[key]; };

// A reply that is a file: saved by the browser under the name the server gives.
export async function download(path, body, fallback, code = "") {
  const init = body === undefined ? { method: "GET", headers: { "X-Setup-Code": code } }
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const sent = SW.heldGrant();
  const r = await fetch("/setup/api/" + path, { ...init, credentials: "same-origin" });
  if (!r.ok) { let d = {}; try { d = await r.json(); } catch { /* not JSON */ } throw hubError(r.status, d, sent); }
  const m = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "");
  const url = URL.createObjectURL(await r.blob());
  const a = h("a", { href: url, download: m ? m[1] : fallback });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

// A request whose body is a file; the code goes in a header, never in the address. `progress(share)` follows the upload.
function upload(path, file, code, progress, onXhr) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest(), sent = SW.heldGrant();
    if (onXhr) onXhr(x);
    x.open("POST", "/setup/api/" + path);
    x.withCredentials = true;
    x.setRequestHeader("Content-Type", "application/zip");
    x.setRequestHeader("X-Setup-Code", code);
    if (progress) x.upload.onprogress = (e) => { if (e.lengthComputable && e.total) progress(e.loaded / e.total); };
    x.onload = () => {
      let d;
      try { d = JSON.parse(x.responseText); } catch { d = { error: `HTTP ${x.status}` }; }
      if (x.status < 200 || x.status >= 300 || d.error) reject(hubError(x.status, d, sent)); else resolve(d);
    };
    x.onerror = () => reject(Object.assign(new Error(SW.t("common_hub_no_answer")), { unreachable: true }));
    x.onabort = () => reject(Object.assign(new Error(SW.t("common_cancel")), { aborted: true }));
    x.send(file);
  });
}

const BACKUP_MARK = [0x46, 0x4b, 0x45, 0x4e, 0x43, 0x31, 0, 0];     // the first bytes of an encrypted backup ("FKENC1" and two zero bytes)

// Whether the chosen file starts with the encrypted-backup mark; the summary the Hub sends back carries no `encrypted` key
async function isEncryptedBackup(file) {
  try {
    const lead = new Uint8Array(await file.slice(0, BACKUP_MARK.length).arrayBuffer());
    return lead.length === BACKUP_MARK.length && BACKUP_MARK.every((b, i) => lead[i] === b);
  } catch { return false; }
}

const bkHead = (col, label, prio) => h("div", { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": prio }, label);
const bkCell = (col, prio, key, ...kids) => h("div", { class: "coll__cell", role: "cell", "data-col": col, "data-prio": prio },
  key ? h("span", { class: "coll__key", "aria-hidden": "true" }, key) : null, ...kids);
const bkKind = { daily: "settings_backups_kind_nightly", "pre-restore": "settings_backups_kind_before" };

// Backups on the Hub: a collection; each Download says its result under its own row
function backupRow(b) {
  const at = boxFor("backup:" + b.name);
  const get = SW.btn(SW.t("common_download"), { cls: "btn--ghost", icon: "download", name: SW.t("settings_backups_download_of", { name: b.at }), action: "download",
    run: () => coded(at, async () => {
      working(at, SW.t("settings_backups_preparing"));
      await download("backups/download", { name: b.name, code: theCode() }, b.download);
      SW.result(at, null);
    }) });
  const assurance = mode => ({ label: SW.t("backup_assurance_" + mode), action: "backup-" + mode, run: () => coded(at, async () => {
    working(at, SW.t("settings_backups_preparing"));
    const result = await api("backups/assurance", { name: b.name, mode, code: theCode() });
    const parts = [SW.t("backup_assurance_" + result.integrity)];
    if (result.integrity === "verified") {
      if (result.drill === "isolated") parts.push(SW.t("backup_assurance_isolated"));
      parts.push(SW.t("backup_coverage_" + result.inventory));
      if (result.enterprise) {
        parts.push(SW.t("backup_assurance_enterprise"));
        const prior = result.enterprise.last_drill;
        if (prior) parts.push(SW.t(prior.ok ? "backup_drill_prior_ok" : "backup_drill_prior_failed", { time: prior.at }));
      }
    }
    SW.result(at, result.integrity === "verified" ? "ok" : "warn", parts.join(" "));
  }) });
  const more = SW.iconBtn("more", SW.t("common_actions"));
  SW.menu(more, [assurance("verify"), assurance("drill")], { label: SW.t("common_actions") });
  return h("div", { class: "coll__item", role: "rowgroup", "data-key": b.name, "data-id": b.name },
    h("div", { class: "coll__row", role: "row" },
      bkCell("title", 1, null, h("span", { class: "coll__title mono", textContent: b.at }),
        b.encrypted ? SW.status("note", { small: true, text: bkT("settings_backups_encrypted") }) : null),
      bkCell("kind", 2, SW.t("settings_backups_col_kind"), SW.t(bkKind[b.kind] || "settings_backups_kind_here")),
      bkCell("size", 2, SW.t("settings_backups_col_size"), SW.t("settings_backups_size", { kib: Math.max(1, Math.round(b.size / 1024)) })),
      bkCell("actions", 1, null, h("div", { class: "bk-row-actions" }, get, more))),
    h("div", { class: "coll__row coll__row--result", role: "row", hidden: !at.dataset.state }, h("div", { class: "coll__cell", role: "cell", "aria-colspan": 4 }, at)));
}
function backupList(r) {
  if (!r.backups.length) return h("p", { class: "muted", textContent: SW.t("settings_backups_empty", { folder: r.folder }) });
  const table = h("div", { class: "coll coll--backups", role: "table", "aria-label": SW.t("settings_backups_list") },
    h("div", { class: "coll__head", role: "rowgroup" }, h("div", { class: "coll__row", role: "row" },
      bkHead("title", SW.t("settings_backups_col_made"), 1), bkHead("kind", SW.t("settings_backups_col_kind"), 2), bkHead("size", SW.t("settings_backups_col_size"), 2),
      h("div", { class: "coll__cell", role: "columnheader", "data-col": "actions" }, h("span", { class: "sr" }, SW.t("common_actions"))))),
    ...r.backups.map(backupRow));
  SW.collection(table, { name: "backups" });
  return table;
}

// The two fields of the backup password form: typed twice (the second must match the first)
function passwordFields(set) {
  const one = SW.field({ row: true, type: "secret", name: "backup_password", label: bkT(set ? "settings_backups_password_new_change" : "settings_backups_password_new"),
    hint: bkT("settings_backups_password_hint"), attrs: { autocomplete: "new-password", minlength: "10" }, check: (x) => (x.length >= 10 ? null : bkT("settings_backups_password_short")) });
  const two = SW.field({ row: true, type: "secret", name: "backup_password_again", label: bkT("settings_backups_password_again"), attrs: { autocomplete: "new-password" },
    check: (x) => (x === one._control.value ? null : bkT("settings_backups_password_mismatch")) });
  return [one, two];
}

// Sends the first field's password to the Hub; true when it was set, else the reason is said in `res` (or on the field) and false.
// A locked page throws, for the caller's code prompt.
async function sendPassword(res, one) {
  try { await api("backups/password", { password: one._control.value, code: theCode() }); } catch (x) {
    if (x.locked) { SW.result(res, null); throw x; }
    const code = x.data && x.data.code;
    const err = x.data && x.data.error;
    if (code === "too_short" || err === "too_short") {
      const text = err && err !== "too_short" && err !== "bad origin" ? hubText(err) : bkT("settings_backups_password_short");
      SW.result(res, null); SW.fieldError(one, text); one._control.focus(); return false;
    }
    say(res, SW.unconfirmedText(x) || hubText((err && err !== "bad origin" ? err : "") || x.message), false);
    return false;
  }
  return true;
}

// Turning Enterprise on while no backup password is set (backups are refused then): asks for one, with the Backups page's
// own form, and says it was set. Nothing is asked when a password is set already. A Hub that does not answer yet (it is
// still starting with Enterprise) is asked again for as long as a restart may take; any other failed read falls back to `notes`.
export async function offerBackupPassword(opener, notes = []) {
  let set = true, since = Date.now();
  const restarted = (e) => { if (!e.detail) since = Date.now(); };      // the limit counts from the restart, not from Apply
  document.addEventListener("sw:restart", restarted);
  try {
    for (;;) {
      try { set = !!(await api("backups/list", { code: theCode() })).password_set; break; } catch (e) {
        const away = e.unreachable || e.timeout || [502, 503, 504].includes(e.status);
        if (!away || Date.now() - since > JOB_RESTART_LATE_MS) {
          if (notes.length) SW.toast(notes.join(" "));
          return false;
        }
        await new Promise((done) => setTimeout(done, JOB_RESTART_POLL_MS));
      }
    }
  } finally { document.removeEventListener("sw:restart", restarted); }
  if (set) return false;
  // never on top of another dialog: the question waits for it to close, then reads again: the password may be set by then
  while (document.querySelector("dialog[open]")) {
    await new Promise((done) => setTimeout(done, JOB_RESTART_SWITCH_MS));
    if (document.querySelector("dialog[open]")) continue;
    try { if ((await api("backups/list", { code: theCode() })).password_set) return false; } catch (e) { /* no answer: still asked */ }
  }
  if (!opener?.isConnected) opener = document.activeElement;
  const [one, two] = passwordFields(false);
  const saved = await SW.ask({ kind: "entry", opener, fields: [one, two], title: bkT("settings_backups_password_set"), confirm: bkT("settings_backups_password_set"),
    text: SW.t("features_enterprise_backup_password"), body: SW.banner({ kind: "warn", inline: true, text: bkT("settings_backups_password_warning") }),
    run: async (_values, { result }) => {
      let ok = false;
      await needCode(async () => { ok = await sendPassword(result, one); });
      return ok;
    } });
  if (saved) SW.toast(bkT("settings_backups_password_saved"));
  return !!saved;
}

// The backup password: typed twice, never shown again; the Hub keeps it where only root reads it. `said(text)` reads the list
// again and says the result in the new pane
function passwordPane(r, said, result) {
  const set = !!r.password_set, res = sbox(), state = h("p", { class: "muted", tabindex: "-1", textContent: bkT(set ? "settings_backups_password_is_set" : "settings_backups_password_none") });
  const [one, two] = passwordFields(set);
  const form = h("form", { id: "set-backups-password", novalidate: true });
  const submitBtn = h("button", { class: "btn btn--primary", type: "submit", textContent: bkT(set ? "settings_backups_password_change" : "settings_backups_password_set") });
  let saving = false;
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    if (saving) return;
    const bad = [one, two].filter((f) => { const err = f._check(); SW.fieldError(f, err || null); return !!err; });
    if (bad.length) return bad[0]._control.focus();
    return needCode(async () => {
      saving = true;
      SW.busy(submitBtn, SW.t("common_saving"));
      working(res, SW.t("common_saving"));
      try {
        if (!(await sendPassword(res, one))) return;
        one._control.value = two._control.value = "";
        await said(bkT("settings_backups_password_saved"));
      } finally {
        saving = false;
        SW.idle(submitBtn);
      }
    });
  });
  const drop = SW.btn(bkT("settings_backups_password_remove"), { cls: "btn--ghost", action: "remove-backup-password", run: (e) => confirmed({ kind: "destructive", opener: e.currentTarget,
    title: bkT("settings_backups_password_remove_title"), text: bkT("settings_backups_password_remove_text"), confirm: SW.t("common_remove") },
  "backups/password/remove", {}, () => said(bkT("settings_backups_password_removed"))) });
  form.append(one, two, h("div", { class: "actions" }, submitBtn, set ? drop : null), res);
  if (result) SW.result(res, "ok", result);
  return h("div", { class: "backup-password" }, h("h3", { class: "settings__heading", textContent: bkT("settings_backups_password_heading") }), state, SW.banner({ kind: "warn", inline: true, text: bkT("settings_backups_password_warning") }), form);
}

// Keep nightly backups for: its own small form group (the list it comes with needs the code), saved by the group's Save
function keepForm(r) {
  const days = SW.field({ row: true, type: "number", mono: true, name: "days", label: SW.t("settings_backups_keep"), value: String(r.keep_days),
    unit: SW.t("settings_backups_days"), hint: SW.t("settings_backups_keep_hint"), check: whole(1, 365, "settings_backups_keep_error") });
  const res = sbox();
  const form = h("form", { class: "group group--flat", id: "set-backups-keep", novalidate: true },
    h("span", { class: "group__title sr", textContent: SW.t(SET_KEY.backups) }), h("div", { class: "group__body" }, days),
    h("div", { class: "group__foot" }, res, h("button", { class: "btn btn--primary", type: "submit", textContent: SW.t("settings_backups_save") })));
  let kept = null;
  SW.formGroup(form, { title: SW.t(SET_KEY.backups), send: async (key, value) => {
    try { kept = (await api("backups/keep", { days: Number(value), code: theCode() })).days; } catch (e) { throw setRefusal(form, Object.assign(e, { data: { ...(e.data || {}), field: key } })); }
    return {};
  }, onSaved: () => { if (kept != null) setTimeout(() => SW.result(res, "ok", SW.t("settings_backups_keep_saved", { count: kept })), 60); } });
  return form;
}

function unlockRestore(opener) {
  const pw = SW.field({ type: "secret", name: "restore_password", label: bkT("settings_restore_password"), hint: bkT("settings_restore_password_hint"),
    attrs: { autocomplete: "off" }, check: (x) => (x ? null : bkT("settings_restore_password_need")) });
  return SW.ask({ kind: "entry", opener, fields: [pw], title: bkT("settings_restore_password"), confirm: SW.t("common_check"),
    run: async ([password], { result }) => {
      let summary = null;
      await needCode(async () => {
        try {
          summary = await api("restore/password", { password, code: theCode() });
        } catch (x) {
          if (x.locked) throw x;
          SW.result(result, "bad", SW.unconfirmedText(x) || hubText(x.data?.error || x.message));
          if (x.data?.code === "wrong_password") pw._control.focus();
        }
      });
      return summary || false;
    } });
}

// A backup of the old Spoolman kind is imported into the built-in inventory; its report is shown before the confirm
function showImportPreview(into) {
  api("inventory/restore-preview").then((r) => {
    const rep = r && r.report;
    if (!rep) return;
    const c = rep.counts || {};
    const words = SW.t("inv_restore_import_preview", { vendors: c.vendors ?? 0, filaments: c.filaments ?? 0, spools: c.spools ?? 0 });
    into.append(h("p", { "data-import-preview": "", textContent: words === "inv_restore_import_preview"
      ? `This backup is imported into the built-in inventory: ${c.vendors ?? 0} vendors, ${c.filaments ?? 0} filaments and ${c.spools ?? 0} spools.` : words }));
  }).catch((e) => into.append(h("p", { role: "status", "data-import-preview": "", textContent: SW.t("inv_restore_preview_unread", { reason: hubText(e.message) }) })));
}

// the typed-word confirm: the summary in short, what a restore does, and for a backup from another machine and for an
// encrypted one the sentence each needs
function restoreAsk(s, opener) {
  const para = (text) => h("p", { class: "dialog__text", textContent: text });
  const same = S.restore_database === "same";
  return SW.ask({ kind: "typed", word: "restore", opener,
    title: SW.t("settings_restore_title"), text: SW.t("settings_restore_short", { host: s.host || SW.t("settings_restore_summary_unrecorded"), created: s.created }),
    body: h("div", {}, para(same ? SW.t("settings_restore_pg_body") : SW.t("settings_restore_body")), !same && s.other_host ? para(SW.t("reader_setup_again")) : null,
      !same && !s.host ? para(SW.t("settings_restore_summary_maybe_old_hub")) : null,
      s.encrypted ? para(SW.t("settings_restore_encrypted_password")) : null), confirm: SW.t("settings_restore_confirm"),
    run: async (values, { result }) => {
      let r = null;
      await needCode(async () => {
        try {
          r = await api("job", { name: "restore", confirm: values[0].trim(), sha256: s.sha256, code: theCode() });
        } catch (x) {
          if (x.locked) throw x;
          const err = x.data && x.data.error;
          SW.result(result, "bad", SW.unconfirmedText(x) || hubText((err && err !== "bad origin" ? err : "") || x.message));
        }
      });
      return r || false;
    } });
}

// Restore: three steps the person goes through
function restoreSteps() {
  const rbox = boxFor("restore"), sum = h("div", { class: "settings__summary" }), actions = h("div", { class: "actions" });
  const file = SW.field({ type: "file", label: SW.t("settings_restore_file"), accept: ".zip,.enc,application/zip", attrs: { "aria-required": "false" } });
  const bar = SW.progress({ name: SW.t("settings_restore_uploading"), value: 0 });
  bar.hidden = true;
  let activeXhr = null, uploading = false;
  const go = SW.btn(SW.t("settings_restore_step2"), { cls: "btn--primary", action: "upload-check", run: () => start() });
  const cancelUpload = SW.btn(SW.t("common_cancel"), { cls: "btn--ghost", action: "cancel-upload", run: () => { if (activeXhr) activeXhr.abort(); } });
  cancelUpload.hidden = true;
  const mk = (n, title, ...kids) => h("li", { class: "steps__step" }, h("span", { class: "steps__num" }, String(n), h("span", { class: "sr", hidden: true }, " " + SW.t("status_done"))),
    h("div", { class: "steps__body" }, h("h4", { class: "steps__title", textContent: title }), ...kids));
  const list = [mk(1, SW.t("settings_restore_step1"), file), mk(2, SW.t("settings_restore_step2"), h("div", { class: "actions" }, go, cancelUpload), bar, rbox), mk(3, SW.t("settings_restore_confirm"), sum, actions)];
  const steps = h("ol", { class: "steps" }, ...list);
  let stage = 1, summary = null;
  const paint = () => {
    const chosen = file._control.files.length > 0;
    list.forEach((li, i) => {
      if (i + 1 < stage) li.dataset.state = "done"; else delete li.dataset.state;
      if (i + 1 === stage) li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
      li.querySelector(".steps__num .sr").hidden = !(i + 1 < stage);
    });
    SW.disable(go, chosen ? null : SW.t("settings_restore_first"));
    go._refused = () => file._control.focus();
    sum.hidden = actions.hidden = stage < 3;
    const wrap = steps.closest(".settings__group");
    if (wrap) wrap._hold = stage > 1;            // a chosen zip or a checked upload is not drawn away by a read of the group
  };
  const reset = () => { file._control.value = ""; file._control.dispatchEvent(new Event("change")); summary = null; sum.replaceChildren(); actions.replaceChildren(); stage = 1; SW.result(rbox, null); paint(); };
  file._control.addEventListener("change", () => { stage = file._control.files.length ? 2 : 1; summary = null; sum.replaceChildren(); actions.replaceChildren(); bar.hidden = true; SW.result(rbox, null); paint(); });
  const start = () => {
    if (uploading) return;
    if (!file._control.files.length) { say(rbox, SW.t("settings_restore_error_file"), false); return; }
    return coded(rbox, async () => {
      uploading = true;
      SW.busy(go, SW.t("settings_restore_uploading"));
      cancelUpload.hidden = false;
      working(rbox, SW.t("settings_restore_uploading"));
      bar.hidden = false;
      SW.setProgress(bar, 0);
      let s;
      try {
        const chosen = file._control.files[0], encrypted = await isEncryptedBackup(chosen);     // the Hub's summary does not say it
        s = await upload("restore/upload", chosen, theCode(), (share) => SW.setProgress(bar, share, Math.round(share * 100) + " %"), (x) => { activeXhr = x; });
        if (encrypted) s = { ...s, encrypted: true };
      } catch (e) {
        if (e.locked) throw e;
        if (e.aborted) SW.result(rbox, null);
        else say(rbox, e.status === 413 ? SW.t("settings_restore_error_large") : hubText(e.message), false);
        return;
      } finally {
        uploading = false;
        activeXhr = null;
        cancelUpload.hidden = true;
        bar.hidden = true;
        SW.idle(go);
      }
      SW.result(rbox, null);
      checked(s);
    });
  };
  const line = (key, vars, cls) => h("p", { class: cls || "", textContent: SW.t(key, vars) });
  const same = S.restore_database === "same";      // the Hub's own database restore: its files and certificate stay
  const checked = (s) => {
    summary = s;
    stage = 3;
    if (s.needs_password) sum.replaceChildren(h("p", {}, SW.status("note", { small: true, text: bkT("settings_restore_summary_encrypted") })),
      s.sha256 ? h("p", { class: "mono", textContent: SW.t("settings_restore_summary_sha", { hash: s.sha256 }) }) : null);
    else sum.replaceChildren(...[
      line("settings_restore_summary_backup", { host: s.host || SW.t("settings_restore_summary_unrecorded"), created: s.created, version: s.kit || SW.t("settings_restore_summary_unrecorded") }),
      line(s.spoolman || s.native_inventory ? "settings_restore_summary_files_db" : "settings_restore_summary_files", { count: s.files }),
      line("settings_restore_summary_features", { list: s.modules.join(", ") || SW.t("common_none") }),
      Array.isArray(s.etc_files) && s.etc_files.length && h("p", { class: "mono", textContent: SW.t("settings_restore_summary_etc_files", { list: s.etc_files.join(", ") }) }),
      Array.isArray(s.host_files) && s.host_files.length && h("p", { class: "mono", textContent: SW.t("settings_restore_summary_host_files", { list: s.host_files.join(", ") }) }),
      s.replaces_data && h("p", {}, SW.status("needs_look", { small: true, text: SW.t(same ? "settings_restore_pg_replaces" : "settings_restore_summary_replaces") })),
      !same && s.other_host && h("p", {}, SW.status("note", { small: true, text: SW.t("settings_restore_summary_other_host") })),
      !same && !s.host && h("p", {}, SW.status("note", { small: true, text: SW.t("settings_restore_summary_maybe_old_hub") })),
      line(same ? "settings_restore_pg_code" : "settings_restore_summary_code"),
      h("p", { class: "mono", textContent: SW.t("settings_restore_summary_sha", { hash: s.sha256 }) }),
      s.encrypted && line("settings_restore_summary_encrypted_line")].filter(Boolean));
    if (s.spoolman) showImportPreview(sum);
    actions.replaceChildren(
      s.needs_password
        ? SW.btn(SW.t("common_check"), { cls: "btn--primary", action: "unlock-backup", run: async (e) => {
          const unlocked = await unlockRestore(e.currentTarget);
          if (unlocked) checked({ ...unlocked, encrypted: true });        // opened with its password: the summary and the confirm say so
        } })
        : SW.btn(SW.t("settings_restore_button"), { cls: "btn--danger", action: "restore", run: async (e) => {
          const started = await restoreAsk(s, e.currentTarget);
          if (started) { reset(); followApply(true, started); }
        } }),
      SW.btn(SW.t("settings_restore_discard"), { cls: "btn--ghost", action: "discard-upload", run: () => settingAct(rbox, "restore/forget", {}, () => reset()) }));
    paint();
    actions.querySelector("button").focus();
  };
  paint();
  return steps;
}

// The restore steps, after what is typed on the Hub instead; or only the words of why this Hub has no restore here
function restorePart() {
  const words = (cls, key) => h("p", { class: cls, textContent: SW.t(key) });
  const way = S.restore_database;
  if (way === "closed") return [words("settings__restore-closed", "settings_restore_closed")];
  if (way === "remote") return [words("settings__restore-closed", "settings_restore_remote")];
  const before = way === "same" ? "settings_restore_pg_before" : way === "new" ? "settings_restore_pg_new" : null;
  return [before && words("settings__restore-before", before), restoreSteps()].filter(Boolean);
}

export function backupsGroup() {
  const feature = S.modules.find((m) => m.name === "backup"), box = boxFor("backup"), list = h("div");
  const warn = SW.banner({ kind: "warn", inline: true, text: SW.t("settings_backups_warning") });
  warn.hidden = true;    // only the list says whether a password is set, and a locked page has no list
  // backups refused while Enterprise is on without a backup password (the list's `backups_stalled`; an older Hub sends none)
  const stalled = SW.banner({ kind: "warn", inline: true, text: SW.t("settings_backups_stalled") });
  stalled.classList.add("backups__stalled");
  stalled.hidden = true;
  // a restore of the database that is not finished, in `datastore verify`'s words
  const unfinished = SW.banner({ kind: "warn", inline: true, text: "" });
  unfinished.classList.add("backups__unfinished");
  unfinished.hidden = true;
  let said = null;
  const el = setGroup("backups", { desc: SW.t("settings_backups_desc"), badges: [badge("settings_backups_nightly", feature && feature.on ? "on" : "off")], body: [] });
  const body = el.querySelector(".group__body");
  const show = async () => {
    try {
      const r = await api("backups/list", { code: theCode() });
      const result = said;
      said = null;
      warn.hidden = !!r.password_set;                // "the zip is not encrypted" holds only while no password is set
      stalled.hidden = r.backups_stalled !== true;
      unfinished.hidden = !r.restore_unfinished;
      unfinished.querySelector(".banner__text").textContent = r.restore_unfinished ? hubText(r.restore_unfinished) : "";
      list.replaceChildren(passwordPane(r, async (text) => {
        said = text; await show(); const s1 = list.querySelector(".backup-password > p"); if (s1) s1.focus();
        callLoadGroup("security", { quiet: true });
      }, result), backupList(r), keepForm(r));
    } catch (e) { if (e.locked) throw e; say(list, hubText(e.message), false); }
  };
  // Back up now: the job's strip follows it; the list reads again when it has ended
  let backingUp = false;
  const now = SW.btn(SW.t("settings_backups_now"), { cls: "btn--primary", action: "backup-now", run: () => {
    if (backingUp) return;
    return needCode(async () => {
      backingUp = true;
      SW.busy(now, SW.t("settings_backups_running"));
      const wrap = el.closest(".settings__group");
      working(box, SW.t("settings_backups_running"));
      try {
        let r;
        try { r = await api("job", { name: "backup", code: theCode() }); } catch (e) {
          if (e.locked) { SW.result(box, null); throw e; }
          say(box, hubText(e.message), false);
          return;
        }
        if (wrap) wrap._hold = true;
        const end = await SW.setting("waitJob")(r.job_run);
        if (wrap) wrap._hold = false;
        const tell = (e) => {
          if (e && e.state === "unknown") say(box, e.text, "warn");
          else say(box, SW.t(e && e.state === "failed" ? "settings_backups_failed" : "settings_backups_done"), !(e && e.state === "failed"));
        };
        tell(end);
        if (end && end.later) end.later.then((e) => { if (backingUp) return; tell(e); if (SW.lock.state !== "locked") return show(); });
        if (SW.lock.state !== "locked") await show();
      } finally {
        backingUp = false;
        SW.idle(now);
      }
    });
  } });
  body.append(warn, stalled, unfinished,
    h("div", { class: "actions" }, now), box,
    heading("settings_backups_list"), codeRead("common_list_locked", list, show),
    h("div", { "data-screen": "restore" }, heading("settings_restore_heading"), ...restorePart()));
  queueMicrotask(() => openScreen(el));       // #backup/restore (an app's hand-off) lands here
  return el;
}
