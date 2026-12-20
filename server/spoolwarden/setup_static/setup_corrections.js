// Share corrections on the Hub page: Settings > Label Reader switch, Corrections waiting card, and Recently added notes.
import { h, api, hubError, needCode, theCode, say, working, card, hubText } from "./setup_core.js";
import { later } from "./setup_regions.js";
import { destroy } from "./setup_form_kit.js";
import { followApply } from "./setup_tabs.js";
import { setSeen, callLoadGroup, callPaintList, megabytes } from "./setup_settings_ui.js";
import { recTime, recViewer, recChange, recValue } from "./setup_intake_record.js";

const SW = globalThis.SW;
export const CORR_KEY = "label_reader.share_corrections";
const CORR_AFTER_MS = 2500;
let corrOn = false;

export async function corrSaved() {
  try { const g = await api("settings/general"); corrOn = !!(g.values && g.values[CORR_KEY]); } catch { corrOn = false; }
  return corrOn;
}
export async function corrCount() {
  try { return Number((await api("label-reader/corrections")).count) || 0; } catch { return null; }
}
function corrFail(box, e) {
  say(box, hubText(e.message), false);
  const code = e.data && e.data.code;
  if (code) box.setAttribute("data-code", code); else box.removeAttribute("data-code");
}
export const corrNote = (key, vars) => SW.banner({ kind: "info", inline: true, text: SW.t(key, vars) });
const corrLink = (text) => h("a", { href: "#settings/label-reader", class: "recent__corr-link", on: { click: () => { globalThis.__swCorrArrived = true; } } }, text);
// a dialog whose run sends a request with the code and shows a refusal in the dialog; resolves with the reply or null
// (after a refusal `refused` runs first: what the dialog asked about may have changed)
async function corrAsk(q, path, body, refused) {
  let no = false;
  const got = await SW.ask({ ...q, run: async (_values, { result }) => {
    let r = null;
    await needCode(async () => {
      try { r = await api(path, { ...body, code: theCode() }); } catch (e) {
        if (e.locked) throw e;
        no = true;
        corrFail(result, e);
      }
    });
    return r || false;
  } });
  if (!got && no) await refused();
  return got;
}

// Features, turning Label Reader: On this Hub off while corrections wait: a warn line, or null
export async function corrWarn() {
  const n = await corrCount();
  return n ? SW.banner({ kind: "warn", inline: true, text: SW.t("features_corr_warn", { count: n }) }) : null;
}

// ----- the switch, in the Label Reader group (10.5.1) -----
// Resolves with {node, send, before, done, again}: `node` goes in the group's body; `send` is the group's sender for the key;
// `before(keys)` may stop a save (switching off while corrections wait asks first); `done(keys)` words what the save also did;
// `again()` is what Save does when nothing changed but the reader is set differently from the Hub.
export function corrSwitch(g) {
  const saved = !!(g.values && g.values[CORR_KEY]), local = !!g.local_intake_on, here = !!g.local_intake_installed;
  const s = { deleteWaiting: false, deleted: 0, restarted: false, differs: false };
  const check = SW.check({ name: CORR_KEY, label: SW.t("settings_corr_label"), desc: SW.t("settings_corr_text"), checked: saved, disabled: !local || !here });
  const input = check._control, line = h("div", { class: "settings__corr-line" });
  input.setAttribute("role", "switch");
  input.dataset.effect = "applies";            // the reader is set in a short job: the group waits for it
  const needs = () => SW.banner({ kind: "info", inline: true, text: SW.t("settings_corr_needs_reader"),
    actions: [h("a", { class: "btn", href: "#features", textContent: SW.t("nav_features") })] });
  const paint = (st) => {
    if (st.reason === "off" || st.reason === "not_installed") line.replaceChildren(needs());
    else if (st.reason === "too_old") line.replaceChildren(SW.banner({ kind: "info", inline: true, text: SW.t("settings_corr_too_old"),
      actions: [h("a", { class: "btn", href: "#updates", textContent: SW.t("nav_updates") })] }));
    else if (st.reason === "no_answer") line.replaceChildren(SW.banner({ kind: "warn", inline: true, text: SW.t("settings_corr_no_answer") }));
    else if (st.differs) { s.differs = true; line.replaceChildren(SW.banner({ kind: "warn", inline: true, text: SW.t("settings_corr_differs") })); }
    else line.replaceChildren();
    if (["off", "not_installed", "too_old", "no_answer"].includes(st.reason)) input.disabled = true;
  };
  if (!local) paint({ reason: "off" });
  else if (!here) paint({ reason: "not_installed" });
  else {
    input.disabled = true;                      // until the reader has said how it is set
    // a reader that is not well answers with its `error` too, so the state is in the refusal's data then; a refusal
    // without it (the Hub did not answer, or answered with no reader state) says so instead of a silent switch
    const known = (d) => { input.disabled = false; if (d && d.share_corrections) paint(d.share_corrections); };
    api("settings/local-intake").then(known, (e) => (e && e.data && e.data.share_corrections ? known(e.data) : paint({ reason: "no_answer" })));
  }
  const node = h("div", { class: "settings__corr" }, check, line);
  const form = () => node.closest("form");
  const send = async (value) => {
    const body = { values: { [CORR_KEY]: value }, code: theCode() };
    if (!value && s.deleteWaiting) body.delete_waiting = true;
    let r;
    try { r = await api("settings/general", body); } catch (e) {
      if (e.locked) throw e;
      throw Object.assign(e, { text: () => hubText(e.message), field: undefined });
    }
    s.deleted = Number(r.deleted) || 0;
    s.restarted = !!(r.jobs && r.jobs.length);
    return s.restarted ? { applies: true, job_run: r.job_run } : {};
  };
  // Cancel saves nothing; Keep them and Delete them save the group
  const before = async (keys) => {
    s.deleteWaiting = false;
    if (!keys.includes(CORR_KEY) || input.checked || !saved) return true;
    const n = await corrCount();
    if (!n) return true;
    let choice = "keep";
    const del = SW.btn(SW.t("settings_corr_delete"), { cls: "btn--danger btn--solid", action: "delete-corrections", run: () => { choice = "delete"; del.closest("form").requestSubmit(); } });
    const yes = await SW.ask({ kind: "confirm", title: SW.t("settings_corr_stop_title"), text: SW.t("settings_corr_stop_body", { count: n }), confirm: SW.t("settings_corr_keep"),
      extra: [del], opener: input,
      open: (dlg, opener) => {
        const foot = dlg.querySelector(".dialog__foot");
        foot.replaceChildren(foot.querySelector('[data-action="cancel"]'), foot.querySelector('[data-action="confirm"]'), del);
        SW.openModal(dlg, opener);
      } });
    if (!yes) return false;
    s.deleteWaiting = choice === "delete";
    return true;
  };
  // the group names a saved field by its label; the design's result says "Share corrections"
  const named = (text) => text.split(SW.t("settings_corr_label")).join(SW.t("settings_corr_heading"));
  const done = (keys) => [keys.includes(CORR_KEY) && s.deleted ? SW.t("settings_corr_deleted", { count: s.deleted }) : null,
    keys.includes(CORR_KEY) && s.restarted ? SW.t("settings_corr_restarted") : null].filter(Boolean).join(" ");
  // the reader is set differently from the Hub: Save sets it again, with no change of the switch
  const again = async () => {
    if (!s.differs) return false;
    await needCode(async () => {
      const res = form().querySelector(".group__foot .result");
      working(res, SW.t("common_saving"));
      let r;
      try { r = await api("job", { name: "local_intake_share", code: theCode() }); } catch (e) {
        if (e.locked) { SW.result(res, null); throw e; }
        say(res, hubText(e.message), false);
        return;
      }
      const end = await SW.setting("waitJob")(r.job_run);
      const tell = (e) => {
        if (e && e.state === "unknown") { say(res, e.text, "warn"); if (e.later) e.later.then(tell); return; }
        if (e && e.state === "failed") { say(res, SW.t("settings_corr_set_failed"), false); return; }
        callLoadGroup("label-reader", { quiet: true, fresh: true, result: ["ok", [SW.t("form_saved_fields", { fields: SW.t("settings_corr_heading") }), SW.t("settings_corr_restarted")].join(" ")] });
      };
      tell(end);
    });
    return true;
  };
  return { node, send, before, done, named, again };
}

// ----- Corrections waiting (10.5.2): a card under the Label Reader group -----
const corrWhen = (at) => (typeof at === "number" ? recTime(new Date(at * 1000).toISOString()) : recTime(String(at || "")));
const corrReason = (r) => (typeof r === "string" ? r.trim() : "");

// the log of the job that just ended: its lines without the step marks; none when a newer run has replaced it
async function corrJobLines(run) {
  try {
    const r = await api("job");
    if (run && r.run !== run) return [];
    return String(r.text || "").split("\n").map((l) => l.trim()).filter((l) => l && !l.startsWith("==>"));
  } catch { return []; }
}

export function correctionsCard(on, reader = true) {   // `reader`: the reader module is on; off, there is no queue to read
  // a card of its own, not a group: it has no Save and is not one of the ten
  const tid = "set-corr-title", count = h("span", { class: "corr__count muted mono", role: "status" });
  const res = h("p", { class: "result", role: "status" }), body = h("div", { class: "corr__body" });
  const el = h("section", { class: "card corr", id: "set-corrections", "aria-labelledby": tid, hidden: !on },
    h("div", { class: "corr__head" }, h("h2", { id: tid, tabindex: "-1", textContent: SW.t("settings_corr_title") }), count),
    body);
  let sending = false;

  // `record` is the Hub's: the id of the Recently added record, absent once Recently added no longer keeps it
  // `photos` gets a promise for each queued photo: true once it is shown, false when it cannot be
  function entryRow(e, photos) {
    const rec = e.record || null, c = e.corrected || {}, was = e.predicted || {}, name = [c.vendor || c.brand, c.name].filter(Boolean).join(" ") || String(e.id);
    // the photos as they wait at the reader, not the record's: these are what Send now sends
    const digests = e.photo_digests || [], n = digests.length;
    const url = (number) => `/setup/api/label-reader/corrections/${encodeURIComponent(e.id)}/photos/${number}?digest=${digests[number - 1] || ""}`;
    const note = h("p", { class: "muted corr__photo-failed" });
    const thumbs = digests.map((_, i) => {
      const img = h("img", { class: "thumb__img", alt: "", width: 48, height: 48 });
      photos.push(new Promise((done) => {
        img.addEventListener("load", () => done(true));
        img.addEventListener("error", () => {
          img.replaceWith(SW.icon("warning", "icon--s"));
          note.textContent = SW.t("photo_load_failed");
          done(false);
        });
      }));
      img.src = url(i + 1);
      return h("button", { class: "thumb", type: "button", "aria-label": SW.t("photo_enlarge", { number: i + 1, total: n }), on: { click: (ev) => recViewer(null, n, i, name, ev.currentTarget, url) } },
        img, !i && n > 1 ? h("span", { class: "thumb__count mono", "aria-hidden": "true" }, n) : null);
    });
    if (!n) thumbs.push(h("span", { class: "thumb thumb--none" }, SW.icon("camera", "icon--s"), h("span", { class: "sr" }, SW.t("photo_none"))));
    // every value that is sent is shown: the changed ones as changes, the others in one line
    const keys = [...new Set([...Object.keys(c), ...Object.keys(was)])], changed = (k) => JSON.stringify(c[k] ?? null) !== JSON.stringify(was[k] ?? null);
    const fields = keys.filter(changed), kept = keys.filter((k) => !changed(k) && c[k] != null && c[k] !== "");
    const remove = SW.btn(SW.t("common_remove"), { name: SW.t("settings_corr_remove_named", { name }), action: "remove-correction", run: (ev) => removeOne(e.id, name, ev.currentTarget) });
    return h("li", { class: "revisions__item corr__item", "data-id": String(e.id) },
      h("div", { class: "corr__photo" }, thumbs[0]),
      h("div", { class: "corr__record" },
        rec ? h("a", { href: "#recent/" + encodeURIComponent(rec), textContent: name }) : h("span", { textContent: name }),
        e.created_at ? h("p", { class: "muted" }, h("time", { class: "mono", textContent: corrWhen(e.created_at) })) : null,
        !rec ? h("p", { class: "muted", textContent: SW.t("settings_corr_record_gone") }) : null,
        n ? note : h("p", { class: "muted", textContent: SW.t("photo_none") })),
      h("p", { class: "corr__by muted", textContent: SW.t("settings_corr_read_by", { engine: SW.t(e.source === "cloud" ? "settings_reader_group_cloud" : "settings_reader_group_local") }) }),
      h("div", { class: "corr__changes" },
        fields.length ? h("ul", { class: "changes changes--compact" }, fields.map((k) => recChange(k, was[k], c[k]))) : null,
        kept.length ? h("p", { class: "muted corr__kept", textContent: SW.t("settings_corr_kept", { values: kept.map((k) => recValue(k, c[k])).join(", ") }) }) : null,
        e.note ? h("p", { class: "muted", textContent: SW.t("recent_revision_note", { note: e.note }) }) : null,
        n > 1 ? h("div", { class: "corr__photos" }, thumbs.slice(1)) : null),
      h("div", { class: "corr__remove" }, remove));
  }
  function notQueuedRow(q) {
    const name = q.name || String(q.record || ""), reason = corrReason(q.reason);
    return h("li", { class: "revisions__item corr__item corr__item--not-queued", "data-record": String(q.record || "") },
      h("div", { class: "corr__photo" }, h("span", { class: "thumb thumb--none" }, SW.icon("camera", "icon--s"), h("span", { class: "sr" }, SW.t("photo_none")))),
      h("div", { class: "corr__record" },
        q.record ? h("a", { href: "#recent/" + encodeURIComponent(q.record), textContent: name }) : h("span", { textContent: name }),
        q.at ? h("p", { class: "muted" }, h("time", { class: "mono", textContent: recTime(q.at) })) : null),
      h("div", { class: "corr__changes" },
        SW.banner({ kind: "warn", inline: true, text: reason ? SW.t("settings_corr_not_waiting", { reason }) : SW.t("settings_corr_not_waiting_plain") })),
      h("div", { class: "corr__remove" }, SW.btn(SW.t("common_try_again"), { action: "try-correction-again", run: () => tryAgain(q.record) })));
  }

  const removeOne = (id) => {
    if (sending) return;
    return needCode(async () => {
      working(res, SW.t("common_working"));
      try { await api(`label-reader/corrections/${encodeURIComponent(id)}/remove`, { code: theCode() }); } catch (e) {
        if (e.locked) { SW.result(res, null); throw e; }
        corrFail(res, e);
        return;
      }
      await load(false);
      say(res, SW.t("settings_corr_removed"), true);
    });
  };
  const tryAgain = (record) => {
    if (sending) return;
    return needCode(async () => {
      working(res, SW.t("common_working"));
      let r;
      try { r = await api(`label-reader/corrections/${encodeURIComponent(record)}/retry`, { code: theCode() }); } catch (e) {
        if (e.locked) { SW.result(res, null); throw e; }
        corrFail(res, e);
        return;
      }
      await load(false);
      if (r.state === "waiting") say(res, SW.t("recent_corr_waiting"), true);
      else if (r.state === "not_queued") say(res, corrReason(r.reason) ? SW.t("settings_corr_not_waiting", { reason: corrReason(r.reason) }) : SW.t("settings_corr_not_waiting_plain"), "warn");
      else SW.result(res, null);
    });
  };
  // the card as it is now, with the focus back on the button that was pressed
  async function again(action) {
    await load(false);
    (el.querySelector(`[data-action="${action}"]`) || el.querySelector("h2")).focus();
  }
  async function removeAll(n, opener) {
    if (sending) return;
    const r = await corrAsk({ kind: "destructive", title: SW.t("settings_corr_remove_all_title"), text: SW.t("settings_corr_remove_all_body", { count: n }),
      confirm: SW.t("settings_corr_remove_all"), opener }, "label-reader/corrections/remove-all", {}, () => again("remove-all-corrections"));
    if (!r) return;
    await load(false);
    say(res, SW.t("settings_corr_removed_all", { count: r.removed }), true);
  }
  async function download(review) {
    if (sending) return;
    working(res, SW.t("common_working"));
    try {
      const sent = SW.heldGrant();
      const r = await fetch("/setup/api/label-reader/corrections/package" + (review ? "?review=" + encodeURIComponent(review) : ""), { credentials: "same-origin" });
      if (!r.ok) { let d = {}; try { d = await r.json(); } catch { /* not JSON */ } throw hubError(r.status, d, sent); }
      const m = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "");
      const url = URL.createObjectURL(await r.blob());
      const a = h("a", { href: url, download: m ? m[1] : "corrections.zip" });
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      SW.result(res, null);
    } catch (e) {
      corrFail(res, Object.assign(e, { message: SW.t("settings_corr_package_failed", { reason: hubText(e.message) }) }));
    }
  }
  // Send now: the job strip follows the job; the list is not editable while it runs, and is read again when it ends
  // `seen`: the list as painted, {ids, review}. The Hub sends exactly these corrections, or nothing when one has changed
  async function sendNow(n, seen, opener) {
    if (sending) return;
    const r = await corrAsk({ kind: "confirm", title: SW.t("settings_corr_send_title", { count: n }), text: SW.t("settings_corr_send_body"),
      confirm: SW.t("settings_corr_send_confirm"), opener }, "label-reader/corrections/send", seen, () => again("send-corrections"));
    if (!r) return;
    const asked = r.count || n, wrap = el.closest(".settings__group");
    sending = true;
    for (const b of el.querySelectorAll(".btn")) b.setAttribute("aria-disabled", "true");
    if (wrap) wrap._hold = true;
    say(res, SW.t("settings_corr_sending", { count: asked }), "run");
    const end = await SW.setting("waitJob")(r.job_run);
    const lines = await corrJobLines(r.job_run && r.job_run.run);
    sending = false;
    await load(false);                                     // the hold stays: a quiet read of the group would draw the card anew, without the line below
    const release = () => { if (wrap) { wrap._hold = false; for (const t of ["keydown", "click"]) wrap.removeEventListener(t, release, true); } };
    if (wrap) for (const t of ["keydown", "click"]) wrap.addEventListener(t, release, true);       // the line stays until the person does something else in the group (a Save there reads it again)
    if (end && end.state === "unknown") {
      say(res, end.text, "warn");
      if (end.later) end.later.then(() => { if (!sending) { release(); SW.result(res, null); return load(false); } });       // the strip says how it ended; the line goes, and the counts are read again
      return;
    }
    if (end && end.state === "failed") {
      const at = lines.map((l) => /^Error:/.test(l)).lastIndexOf(true);      // the command's own sentence, as it wrote it (it may wrap)
      const why = at < 0 ? "" : corrReason(lines.slice(at).join(" ").replace(/^Error:\s*/, ""));
      if (/^The result is unknown:/.test(why)) { say(res, SW.t("settings_corr_send_unknown"), "warn"); return; }
      say(res, why ? SW.t("settings_corr_not_sent", { reason: hubText(why) }) : SW.t("settings_corr_not_sent_plain"), false);
      return;
    }
    const got = lines.map((l) => /^Sent (\d+) /.exec(l)).find(Boolean);
    if (got) say(res, SW.t("settings_corr_sent", { count: Number(got[1]) }), true);
    else say(res, SW.t("settings_corr_send_unknown"), "warn");
  }

  function paint(d) {
    const entries = Array.isArray(d.entries) ? d.entries : [], nq = Array.isArray(d.not_queued) ? d.not_queued.filter((q) => q && typeof q === "object") : [];
    const n = Number(d.count) || 0, photos = [];
    count.textContent = n ? SW.t("settings_corr_count", { count: n, size: megabytes(Number(d.bytes) || 0) }) : "";
    const rmAll = n ? SW.btn(SW.t("settings_corr_remove_all"), { cls: "btn--danger", action: "remove-all-corrections", run: (e) => removeAll(n, e.currentTarget) }) : null;
    const pack = SW.btn(SW.t("settings_corr_package"), { action: "download-package", run: () => download(d.review) });
    const go = SW.btn(SW.t("settings_corr_send"), { cls: "btn--primary", action: "send-corrections", run: (e) => sendNow(n, { ids: entries.map((x) => x.id), review: d.review }, e.currentTarget) });
    const list = entries.length || nq.length
      ? h("ul", { class: "revisions__list" }, ...entries.map((e) => entryRow(e, photos)), ...nq.map(notQueuedRow))
      : SW.empty({ icon: "camera", title: SW.t("settings_corr_empty_title"), text: SW.t("settings_corr_empty_text") });
    body.replaceChildren(h("p", { class: "muted", textContent: SW.t(on ? "settings_corr_intro" : "settings_corr_intro_off") }), list,
      h("div", { class: "actions" }, ...[rmAll, pack, go].filter(Boolean)), h("p", { class: "field__hint", textContent: SW.t("settings_corr_package_hint") }), res);
    if (!n) { SW.disable(pack, SW.t("settings_corr_nothing")); SW.disable(go, SW.t("settings_corr_nothing")); }      // beside the buttons, so after they are in
    else if (!on) SW.disable(go, SW.t("settings_corr_send_off"));
    else if (!d.review) SW.disable(go, SW.t("settings_corr_too_old"));
    else if (entries.length > d.send_max) SW.disable(go, SW.t("settings_corr_too_many", { limit: d.send_max }));
    else {                                      // off until every photo that would be sent could be shown
      SW.disable(go, SW.t("common_loading", { title: SW.t("settings_corr_title") }));
      Promise.all(photos).then((shown) => { if (!sending && go.isConnected) SW.disable(go, shown.every(Boolean) ? null : SW.t("settings_corr_photo_failed")); });
    }
    el.hidden = !(on || n > 0 || nq.length > 0);
    if (sending) for (const b of el.querySelectorAll(".btn")) b.setAttribute("aria-disabled", "true");
  }
  function failed(e) {
    const code = e.data && e.data.code, reason = hubText(e.message);
    const text = code === "unreachable" ? SW.t("settings_corr_reader_down") : SW.t("settings_corr_read_error", { reason });
    const state = SW.errorState({ title: SW.t("settings_corr_title"), text, onTry: () => load(false),
      details: (e.path ? `/setup/api/${e.path}\n` : "") + (e.status ? `HTTP ${e.status}: ` : "") + e.message + (code ? `\ncode: ${code}` : "") });
    if (code) state.setAttribute("data-code", code);
    body.replaceChildren(state, res);
    count.textContent = "";
    setSeen.cw = null;
  }
  async function load(first) {
    const L = first && on ? SW.loading(body, { thing: SW.t("settings_corr_title"), items: 3, onTry: () => load(true), title: SW.t("settings_corr_title") }) : null;
    let d = null, err = null;
    try { d = await api("label-reader/corrections"); } catch (e) { err = e; }
    if (L) L.done();
    if (err) {
      if (err.locked) return;
      if (on) { failed(err); el.hidden = false; }                 // switched off and unreadable: nothing is known to wait
    } else {
      setSeen.cw = Number(d.count) || 0;
      paint(d);
    }
    callPaintList();
    if (first && globalThis.__swCorrArrived && !el.hidden && el.isConnected) { globalThis.__swCorrArrived = false; el.scrollIntoView({ behavior: "auto", block: "start" }); }
  }
  if (reader) later(load(true));
  else el.hidden = true;
  return el;
}

export function corrMeta() {
  if (!corrOn) return null;
  const box = h("span", {}, SW.t("recent_corr_meta"), " ", SW.status("on", { small: true }));
  corrCount().then((n) => { if (n) box.append(" ", corrLink(SW.t("recent_corr_meta_waiting", { count: n }))); });
  return box;
}

export function corrAfter(id, slot) {
  SW.result(slot, null);
  if (!corrOn) return;
  setTimeout(async () => {
    if (!slot.isConnected) return;
    try {
      const d = await api(`intake/history/${encodeURIComponent(id)}`), st = d && d.share;
      if (!st) return;
      if (st.state === "waiting") say(slot, [SW.t("recent_corr_waiting"), " ", corrLink(SW.t("recent_corr_link"))], "info");
      else if (st.state === "not_queued") say(slot, corrReason(st.reason) ? SW.t("recent_corr_not_taken", { reason: corrReason(st.reason) }) : SW.t("recent_corr_not_taken_plain"), "warn");
      else if (d.photos === 0) say(slot, SW.t("recent_corr_no_photo"), "info");
    } catch { /* the save stands; this line is only news */ }
  }, CORR_AFTER_MS);
}
