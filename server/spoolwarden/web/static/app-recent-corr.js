// Corrections waiting list, record detail view/edit/ask/revisions, and photo viewer for Recently Added.
import { BASE, HUB_PAGE, SW, act, api, disabled, fill, h, hubGroup, needsHub, note, openHere, resultLine, tt } from "./app-core.js";
import { REC_FIELDS, REC_GROUPS, histMark, recChanges, recFilaments, recInput, recLabel, recNames, recParse, recSame, recShow, recSpools, recWhen } from "./app-recent-helpers.js";

export const hp = (id, what) => `history/${encodeURIComponent(id)}${what ? "/" + what : ""}`;
export const photoUrl = (id, n, thumb = false) => `${BASE}/api/${hp(id, "photos/" + n)}${thumb ? "?thumb=1" : ""}`;
const reasonOf = (r) => (typeof r === "string" ? r.trim() : "");
const notTaken = (r) => (reasonOf(r) ? tt("corr_not_taken", { reason: reasonOf(r) }) : tt("corr_not_taken_plain"));
const notWaiting = (r) => (reasonOf(r) ? tt("corr_not_waiting", { reason: reasonOf(r) }) : tt("corr_not_waiting_plain"));
const shareNote = (shareOn) => (shareOn ? h("p", { class: "muted corr__note" }, SW.icon("info", "icon--s"), " ", tt("corr_save_on")) : null);

function thumbSrc(t) {
  if (typeof t !== "string" || !t) return null;
  if (t.startsWith(`${BASE}/api/`)) return t;
  const m = /^(?:data:(image\/[a-z0-9.+-]+);base64,)?([A-Za-z0-9+/=\s]+)$/i.exec(t);
  if (!m) return null;
  try {
    const bin = atob(m[2].replace(/\s+/g, "")), bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return URL.createObjectURL(new Blob([bytes], { type: m[1] || "image/jpeg" }));
  } catch (e) { return null; }
}

export function shareAfter(ctx, id, slotSay, base) {
  if (!ctx.isShareOn()) return;
  setTimeout(async () => {
    try {
      const d = await api(hp(id)), st = d && d.share;
      if (!st) return;
      const more = st.state === "waiting" ? tt("corr_saved_waiting") : st.state === "not_queued" ? notTaken(st.reason)
        : (d.photos === 0 ? tt("corr_no_photo") : "");
      if (more) slotSay(st.state === "not_queued" ? "warn" : "ok", `${base} ${more}`);
    } catch (e) { /* save stands */ }
  }, 2500);
}

const corrFields = (e) => {
  const was = e.predicted || {}, now = e.corrected || {};
  return Object.keys(now).filter((k) => JSON.stringify(now[k]) !== JSON.stringify(was[k])).map((k) => tt("corr_field_line",
    { field: recLabel(k), was: was[k] == null || was[k] === "" ? "—" : String(was[k]), now: now[k] == null || now[k] === "" ? "—" : String(now[k]) }));
};

function corrThumb(rec, count, name, src, badge) {
  if (!src) return h("span", { class: "thumb thumb--none" }, SW.icon("camera", "icon--s"));
  const inner = [h("img", { class: "thumb__img", alt: "", src, loading: "lazy" }),
    badge > 1 ? h("span", { class: "thumb__count mono", "aria-hidden": "true", textContent: String(badge) }) : null];
  if (!rec || !count) return h("span", { class: "thumb" }, ...inner);
  const btn = h("button", { class: "thumb", type: "button", "aria-label": SW.t("photo_enlarge", { number: 1, total: count }) }, ...inner);
  btn.addEventListener("click", () => viewer({ id: rec, rec: { photos: count, spools: [{ vendor: name }] } }, 1, btn));
  return btn;
}

function corrCard(e, kept, onRemoved) {
  const c = e.corrected || {}, name = [c.vendor || c.brand, c.name].filter(Boolean).join(" ") || String(e.id);
  const rec = e.record && kept.has(e.record) ? e.record : null;
  const img = rec && e.photos ? photoUrl(rec, 1, true) : thumbSrc(e.thumbnail_b64);
  const when = e.created_at, line = h("p", { class: "result", role: "status" });
  const rm = needsHub(SW.btn(tt("corr_remove"), { action: "remove-correction", label: tt("corr_remove_named", { name }), run: (ev) => {
    const button = ev.currentTarget;
    return act(line, SW.t("common_working"), async () => {
      await api(`label-reader/corrections/${encodeURIComponent(e.id)}/remove`, { body: {} });
      card.remove(); SW.toast(tt("corr_removed"), "ok");
      if (onRemoved) onRemoved();
      return null;
    }, { button });
  } }));
  if (rm.setAttribute) rm.setAttribute("aria-label", tt("corr_remove_named", { name }));
  const card = h("li", { class: "corr__card" }, corrThumb(rec, e.photos, name, img, e.photos),
    h("div", { class: "corr__body" },
      rec ? h("a", { href: "#recent/" + rec, textContent: name }) : h("span", { textContent: name }),
      e.record && !rec ? h("p", { class: "muted", textContent: tt("corr_record_gone") }) : null,
      h("p", { class: "muted" }, when ? h("time", { class: "mono", textContent: typeof when === "number" ? recWhen(new Date(when * 1000).toISOString()) : recWhen(when) }) : "",
        when ? " · " : "", tt(e.source === "cloud" ? "corr_cloud" : "corr_on_hub")),
      e.record && !rec || (e.record && rec && !e.photos) ? h("p", { class: "muted corr__photos", textContent: tt("corr_photos_gone") }) : null,
      h("ul", { class: "corr__fields" }, ...corrFields(e).map((t) => h("li", { textContent: t }))),
      e.note ? h("p", { class: "corr__note-line", textContent: tt("corr_note", { note: e.note }) }) : null,
      h("div", {}, rm), line));
  return card;
}

function notQueuedCard(q, kept, records) {
  const r = q.record ? records.find((x) => x.id === q.record) : null, rec = r && kept.has(r.id) ? r.id : null;
  const name = q.name || String(q.record || "");
  return h("li", { class: "corr__card corr__card--not-queued" },
    corrThumb(rec, r && r.photos, name, rec && r.photos ? photoUrl(rec, 1, true) : null, 0),
    h("div", { class: "corr__body" }, rec ? h("a", { href: "#recent/" + rec, textContent: name }) : h("span", { textContent: name }),
      q.at ? h("p", { class: "muted" }, h("time", { class: "mono", textContent: recWhen(q.at) })) : null, note("warn", notWaiting(q.reason))));
}

export async function loadCorr(corr, getRecords) {
  const back = h("p", {}, SW.btn(tt("corr_back"), { action: "back", run: () => { location.hash = "#recent"; } })), body = h("div");
  corr.replaceChildren(back, h("h2", { class: "corr__title", tabindex: "-1", textContent: tt("corr_title") }), body);
  await fill(body, tt("corr_title"), async () => {
    let d;
    try { d = await api("label-reader/corrections"); }
    catch (err) {
      if (err instanceof SW.HubError && [err.data?.code, err.data?.reason].includes("unreachable")) {
        return h("div", {}, note("warn", tt("corr_reader_down")), h("p", {}, SW.btn(SW.t("common_try_again"), { action: "try-again", run: () => loadCorr(corr, getRecords) })));
      }
      throw err;
    }
    const entries = Array.isArray(d.entries) ? d.entries : [], notQueued = Array.isArray(d.not_queued) ? d.not_queued.filter((q) => q && typeof q === "object") : [];
    let n = Number(d.count) || entries.length;
    const records = getRecords(), kept = new Set(records.map((r) => r.id));
    const foot = [h("p", { class: "muted", textContent: tt("corr_foot") }), HUB_PAGE ? h("p", {}, h("a", { class: "btn", href: HUB_PAGE }, SW.t("common_open_hub_page"))) : null];
    const emptyView = () => h("div", {}, SW.empty({ icon: "info", title: tt("corr_empty_title"), text: tt("corr_empty_text") }), ...foot);
    if (!entries.length && !notQueued.length) return emptyView();
    const sizeText = SW.t("recent_size_mb", { value: ((Number(d.bytes) || 0) / 1048576).toFixed(1) });
    const head = h("p", { class: "muted", textContent: tt("corr_head", { count: n, size: sizeText }) }), listEl = h("ul", { class: "corr__list" });
    const wrap = h("div", {}, head, h("p", { class: "muted", textContent: tt(d.opt_in === false ? "corr_off_left" : "corr_intro") }), listEl, ...foot);
    const onRemoved = () => { n = Math.max(0, n - 1); head.textContent = tt("corr_head", { count: n, size: sizeText }); if (!listEl.children.length) wrap.replaceWith(emptyView()); };
    listEl.append(...entries.map((e) => corrCard(e, kept, onRemoved)), ...notQueued.map((q) => notQueuedCard(q, kept, records)));
    return wrap;
  });
  corr.querySelector(".corr__title").focus({ preventScroll: true });
}

export function viewer(c, from, opener) {
  const total = c.rec.photos, name = recNames(c.rec.spools);
  let n = from;
  const img = h("img", { class: "viewer__img", alt: "" }), problem = h("div");
  const prev = SW.btn(SW.t("common_previous"), { action: "previous", run: () => move(-1) });
  const next = SW.btn(SW.t("common_next"), { action: "next", run: () => move(1) });
  const dlg = SW.sheet({ title: SW.t("photo_position", { number: n, total }), cls: "viewer", body: [img, problem],
    foot: [prev, next, SW.btn(SW.t("common_close"), { action: "close", run: () => dlg.close() })] });
  function paint() {
    const position = SW.t("photo_position", { number: n, total });
    problem.replaceChildren(); img.alt = SW.t("photo_viewer_alt", { number: n, total, name }); img.src = photoUrl(c.id, n);
    dlg.querySelector(".sheet__title").textContent = position;
    prev.setAttribute("aria-disabled", String(n === 1)); next.setAttribute("aria-disabled", String(n === total));
    SW.announce(position);
  }
  function move(by) { if (n + by >= 1 && n + by <= total) { n += by; paint(); } }
  img.addEventListener("error", () => problem.replaceChildren(note("warn", SW.t("photo_load_failed")), h("p", {}, SW.btn(SW.t("common_try_again"), { action: "try-again", run: paint }))));
  dlg.addEventListener("keydown", (e) => {
    const to = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
    if (to) move(to); else if (e.key === "Home" && n !== 1) { n = 1; paint(); } else if (e.key === "End" && n !== total) { n = total; paint(); }
  });
  paint(); openHere(dlg, opener);
}

const spoolsHead = (s) => [h("h3", { class: "group__title", textContent: recSpools(s.spool_ids) }),
  s.spool_ids.length > 1 ? h("p", { class: "group__desc", textContent: SW.t("recent_all_apply") }) : null];

export function viewGroup(ctx, c, slot) {
  const s = slot.s, res = resultLine(), foot = h("div", { class: "group__foot", hidden: true }, res);
  slot.say = (kind, text) => { foot.hidden = false; SW.result(res, kind, text); };
  const edit = SW.btn(SW.t("recent_edit"), { icon: "pencil", action: "edit", run: () => { slot.set(editGroup(ctx, c, slot)); slot.group.querySelector(".field__control").focus(); } });
  const row = (f) => {
    const v = s.values[f.key], empty = v == null || v === "";
    return h("div", { class: "kv__row" }, h("dt", { class: "kv__key", textContent: SW.t(f.label) }),
      h("dd", { class: "kv__value" }, empty ? h("span", { class: "muted", textContent: SW.t("common_field_empty_value") })
        : f.kind === "colour" ? [SW.swatch("#" + String(v).replace("#", "")), h("span", { class: "mono", textContent: recShow(f.key, v) })]
          : h("span", { class: f.kind === "text" ? "" : "mono", textContent: recShow(f.key, v) })));
  };
  return hubGroup(h("div", { class: "group" }, h("div", { class: "group__head" }, h("div", {}, ...spoolsHead(s)), edit),
    h("div", { class: "group__body" }, ...REC_GROUPS.map(([gk, label]) => h("div", { class: "detail__section" },
      h("h4", { class: "detail__heading", textContent: SW.t(label) }), h("dl", { class: "kv" }, ...REC_FIELDS.filter((f) => f.group === gk).map(row))))), foot));
}

function editGroup(ctx, c, slot) {
  const s = slot.s, res = resultLine(), fields = {}, title = recSpools(s.spool_ids);
  const field = (f) => fields[f.key] = SW.field({ label: SW.t(f.label), name: f.key, value: recInput(f, s.values[f.key]), mono: f.kind !== "text",
    unit: f.unit ? SW.t(f.unit) : undefined, type: f.kind === "number" || f.kind === "whole" ? "number" : "text", decimal: f.kind === "number",
    placeholder: f.kind === "range" ? f.example : undefined, check: (text) => { if (text === recInput(f, s.values[f.key])) return ""; const p = recParse(f, text); return p[0] ? "" : p[1]; } });
  const cancel = SW.btn(SW.t("common_cancel"), { action: "cancel", run: async () => {
    if (slot.g.dirty() && !(await SW.leaveAsk(SW.t("form_leave_first", { count: slot.g.changed().length, group: title })))) return;
    slot.show(); slot.group.querySelector('[data-action="edit"]').focus();
  } });
  const save = needsHub(SW.btn(SW.t("common_save_changes"), { type: "submit", cls: "btn--primary", action: "save" }));
  const form = h("form", { class: "group", novalidate: true }, h("div", { class: "group__head" }, h("div", {}, ...spoolsHead(s))),
    h("div", { class: "group__body" }, ...REC_GROUPS.map(([gk, label]) => h("div", { class: "detail__section" },
      h("h4", { class: "detail__heading", textContent: SW.t(label) }), ...REC_FIELDS.filter((f) => f.group === gk).map(field)))),
    h("div", { class: "group__foot" }, shareNote(ctx.isShareOn()), res, cancel, save));
  form.addEventListener("submit", (e) => { e.preventDefault(); e.stopImmediatePropagation(); store(); });
  slot.g = SW.formGroup(form, { title });
  // the summary of the invalid fields that SW.formGroup shows on a long form; this form's own submit handler stops that one, so it is made here
  const summarize = (bad) => {
    form.querySelector(".group__summary")?.remove();
    if (form.querySelectorAll(".field").length > 6 && bad.length > 1) {
      form.querySelector(".group__body").prepend(h("div", { class: "group__summary", role: "alert" },
        h("p", { textContent: SW.t("field_error_summary", { count: bad.length }) }),
        h("ul", {}, ...bad.map((f) => h("li", {}, h("a", { href: "#" + f._control.id, textContent: f.querySelector(".field__label").firstChild.textContent,
          on: { click: (e) => { e.preventDefault(); f._control.focus(); } } }))))));
    }
  };
  async function store() {
    const values = {}, bad = [];
    for (const f of REC_FIELDS) {
      const text = fields[f.key]._control.value;
      if (text === recInput(f, s.values[f.key])) { SW.fieldError(fields[f.key], null); continue; }
      const [ok, v] = recParse(f, text);
      SW.fieldError(fields[f.key], ok ? null : v);
      if (!ok) bad.push(fields[f.key]); else if (!recSame(f, s.values[f.key], v)) values[f.key] = v;
    }
    summarize(bad);
    if (bad.length) { bad[0]._control.focus(); return; }
    if (!Object.keys(values).length) { SW.result(res, "neutral", SW.t("common_nothing_changed")); return; }
    const controls = REC_FIELDS.map((f) => fields[f.key]._control);
    for (const e of controls) e.readOnly = true;
    await act(res, SW.t("common_saving"), async () => {
      try {
        const r = await api(hp(c.id, "apply"), { body: { item: s.item, values } });
        const rev = r.revisions[r.revisions.length - 1] || {}, names = recChanges(rev).map((x) => recLabel(x.field));
        slot.g = null; ctx.applied(c, r, slot);
        const said = [SW.t("recent_saved", { count: names.length, fields: names.join(", ") }), ...recFilaments("apply", rev)].filter(Boolean).join(" ");
        slot.say("ok", said); shareAfter(ctx, c.id, (kind, text) => slot.say(kind, text), said);
        return null;
      } finally { for (const e of controls) e.readOnly = false; }
    }, { button: save });
  }
  return form;
}

const recEngine = (p) => {
  const e = p.engine || {}, name = SW.t(e.reader === "local" || p.reader === "local" ? "settings_reader_badge_local" : "settings_reader_engine_cloud");
  return e.model ? SW.t("recent_engine", { engine: name, model: e.model }) : name;
};
const recReread = (p) => h("p", { class: "muted", textContent: SW.t(typeof p.confidence === "number" ? "recent_reread_sure" : "recent_reread",
  { engine: recEngine(p), percent: Math.round((p.confidence || 0) * 100) }) });

function proposal(ctx, c, p, res, prop, text) {
  const tid = SW.uid("prop"), sr = (key) => h("span", { class: "sr", textContent: SW.t(key) }), editing = () => c.slots.some((s) => !!s.g);
  const accept = needsHub(SW.btn(SW.t("common_accept"), { cls: "btn--primary", action: "accept", run: (e) => {
    if (editing()) return null;
    return act(res, SW.t("common_accepting"), async () => {
      const r = await api(hp(c.id, "apply"), { body: { proposal: p.proposal } }), rev = r.revisions[r.revisions.length - 1] || {};
      prop.replaceChildren(); ctx.applied(c, r);
      const said = [SW.t("changes_accepted", { count: p.changes.length, number: rev.n }), ...recFilaments("apply", rev)].filter(Boolean).join(" ");
      shareAfter(ctx, c.id, (kind, t) => SW.result(res, kind, t), said); return said;
    }, { button: e.currentTarget });
  } }));
  const prevSync = c.syncAccept;
  c.syncAccept = () => { if (prevSync) prevSync(); if (accept.isConnected) disabled(accept, editing() ? SW.t("recent_accept_while_editing") : null); };
  disabled(accept, editing() ? SW.t("recent_accept_while_editing") : null);
  const discard = SW.btn(SW.t("common_discard"), { action: "discard", run: () => { prop.replaceChildren(); SW.result(res, "neutral", SW.t("changes_discarded")); text._control.focus(); } });
  return h("section", { class: "changes", "aria-labelledby": tid },
    h("h4", { class: "changes__title", id: tid, textContent: SW.t("recent_suggest_title", { count: p.changes.length, engine: recEngine(p) }) }),
    p.no_photo ? h("p", { class: "muted", textContent: SW.t("recent_ask_no_photo") }) : null,
    recReread(p), p.note ? h("p", { class: "muted", textContent: p.note }) : null,
    h("ul", { class: "changes__list" }, ...p.changes.map((k) => h("li", { class: "changes__item" },
      h("span", { class: "changes__key", textContent: recLabel(k) }), h("span", { class: "changes__old mono" }, sr("changes_was"), recShow(k, p.before[k])),
      h("span", { "aria-hidden": "true", textContent: "→" }), h("span", { class: "changes__new mono" }, sr("changes_becomes"), recShow(k, p.after[k]))))),
    h("p", { class: "changes__note", textContent: SW.t("changes_note") }), shareNote(ctx.isShareOn()), h("div", { class: "actions" }, discard, accept));
}

export function askGroup(ctx, c, slot) {
  const res = resultLine(), prop = h("div");
  const text = SW.field({ type: "textarea", label: SW.t("recent_ask_label"), hint: SW.t("recent_ask_hint"), placeholder: SW.t("recent_ask_placeholder"), max: 500 });
  const send = needsHub(SW.btn(SW.t("recent_ask_button"), { action: "ask", run: () => ask() }));
  const sync = () => disabled(send, text._control.value.trim() ? null : SW.t("recent_ask_reason"), () => text._control);
  const group = h("div", { class: "group" }, h("div", { class: "group__head" }, h("div", {},
    h("h3", { class: "group__title", textContent: SW.t("recent_ask_title") }),
    c.rec.saved.length > 1 ? h("p", { class: "group__desc", textContent: recSpools(slot.s.spool_ids) }) : null)),
    h("div", { class: "group__body" }, text, h("div", {}, send), res, prop));
  text._control.addEventListener("input", sync); sync();
  async function ask() {
    await act(res, SW.t("changes_asking"), async () => {
      prop.replaceChildren(); let p;
      try { p = await api(hp(c.id, "revise"), { body: { item: slot.s.item, note: text._control.value.trim() } }); }
      catch (e) { if (e instanceof SW.HubError && e.data && e.data.code === "ai_off") { group.replaceWith(note("info", SW.t("recent_ask_off"))); return null; } throw e; }
      if (!p.changes.length) return { kind: "neutral", text: SW.t("changes_none") };
      prop.replaceChildren(proposal(ctx, c, p, res, prop, text));
      prop.querySelector('[data-action="accept"]').focus();
      return null;
    }, { button: send, busy: SW.t("common_working"), kept: true });
  }
  return group;
}

export function revisions(ctx, c) {
  const live = c.rec.revisions.filter((v) => !v.undone), last = live[live.length - 1];
  const one = (v) => {
    const changes = recChanges(v);
    const undo = last && last.n === v.n ? needsHub(SW.btn(SW.t("revision_undo", { number: v.n }), { icon: "undo", action: "undo", run: (e) =>
      act(c.res, SW.t("common_working"), async () => {
        const r = await api(hp(c.id, "undo"), { body: { revision: v.n } });
        const done = r.revisions.find((x) => x.n === v.n) || v;
        ctx.applied(c, r);
        return [SW.t("recent_result_undone", { number: v.n }), ...recChanges(done).map((x) => SW.t("recent_revision_value_again", { field: recLabel(x.field), value: recShow(x.field, x.old) })),
          ...recFilaments("undo", done)].filter(Boolean).join(" ");
      }, { button: e.currentTarget, alert: true }) })) : null;
    return h("li", { class: "revisions__item", "data-state": v.undone ? "undone" : null },
      h("p", {}, SW.t(v.by === "ai" ? "recent_revision_ai" : "recent_revision_hand", { number: v.n, time: recWhen(v.at), changes: changes.map((x) => recLabel(x.field)).join(", ") }),
        v.undone ? " " + SW.t("recent_revision_undone") : ""),
      h("div", { class: "changes changes--compact" }, h("ul", { class: "changes__list" }, ...changes.map((x) => h("li", { class: "changes__item" },
        h("span", { class: "changes__key", textContent: recLabel(x.field) }),
        h("span", { class: "changes__old mono" }, h("span", { class: "sr", textContent: SW.t("changes_was") }), recShow(x.field, x.old)),
        h("span", { "aria-hidden": "true", textContent: "→" }),
        h("span", { class: "changes__new mono" }, h("span", { class: "sr", textContent: SW.t("changes_becomes") }), recShow(x.field, x.new)))))),
      v.note ? h("p", { class: "muted", textContent: SW.t("recent_revision_note", { note: v.note }) }) : null, undo);
  };
  c.count.textContent = String(c.rec.revisions.length);
  c.list.replaceChildren(c.rec.revisions.length ? h("ol", { class: "revisions__list" }, ...[...c.rec.revisions].reverse().map(one))
    : h("p", { class: "muted", textContent: SW.t("revision_empty") }));
}
