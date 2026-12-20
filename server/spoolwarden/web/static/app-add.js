// Add spools tab: photos + Label Reader, search/hand entry, draft persistence, preview, and submit.
import { AI, HISTORY, SEALED, SW, act, answer, api, clear, disabled, failed, h, hubBack, hubGroup, isHubGone, needsHub, openHere, refreshStorage, resultLine, whereAndWhy } from "./app-core.js";
import { buildAddCard } from "./app-add-card.js";
import { ADD_ADDED, ADD_ADDED_MAX, ADD_DRAFT, ADD_FIND_LIMIT, ADD_LABEL, ADD_MAX_PHOTOS, ADD_NEW, ADD_PAGE, ADD_RATED, ADD_SENT, duplicateProduct, intakeDefaults, newIntakeItem, addHex, addSummary, ageText, cleanDraft, cleanSent, colourFact, drawFoundSummary, invalid, isObj, keyed, missing, newSaveId, openPhotoSheet, shrinkPhoto, wire, wrong } from "./app-add-helpers.js";
import { readShare } from "./app-recent-helpers.js";

const draftStore = {
  get(key = ADD_DRAFT) { try { const v = localStorage.getItem(key); return v ? JSON.parse(v) : null; } catch { return null; } },
  put(text, key = ADD_DRAFT) { try { localStorage.setItem(key, text); return true; } catch { return false; } },
  drop(key = ADD_DRAFT) { try { localStorage.removeItem(key); } catch { /* nothing to drop */ } },
  works() { try { localStorage.setItem(ADD_DRAFT + ".probe", "1"); localStorage.removeItem(ADD_DRAFT + ".probe"); return true; } catch { return false; } },
};

const addLine = (kind, text) => h("p", { class: "add__line", "data-state": kind },
  SW.shape({ ok: "s-filled", bad: "s-octagon", warn: "s-triangle", info: "s-diamond", neutral: "s-hollow" }[kind]), h("span", {}, text));
const addGroup = (title, ...kids) => { const id = SW.uid("g"); return h("section", { class: "group add__group", "aria-labelledby": id }, h("header", { class: "group__head" },
  h("h2", { class: "group__title", id }, title)), h("div", { class: "group__body" }, ...kids)); };

export function addTab() {
  const tabId = (() => { try { let v = sessionStorage.getItem("spoolwarden.tab"); if (!v) sessionStorage.setItem("spoolwarden.tab", v = Math.random().toString(36).slice(2)); return v; } catch { return Math.random().toString(36).slice(2); } })();
  let items = [], photos = [], readId = null, tag = null, found = null, previewed = false, edited = null, problemsShown = false, working = null, hubDown = false, hubTimer = 0;
  let rev = 0, started = 0, changedAt = 0, pending = null, keeping = true, wrote = false, saveTimer = 0, nextId = 1, memo = null;
  let vendorTare = new Map(), rows = [], more = false, page = 1, findStamp = 0, foundAt = 0, pendingFind = false;
  const cards = new Map(), deferred = [];
  let shared = "";      // the note as a restored draft brought it: it goes when all the cards it came with were added elsewhere
  let slot = ADD_DRAFT;      // where this tab keeps its cards: ADD_NEW from the time a draft was on offer until it is restored or discarded
  let offered = null, open = null;      // the last preview's word on save ids; the Add that was sent and has no answer yet

  const lines = h("div", { class: "add__notes" }), draftBox = h("div", { class: "add__draft" }), openBox = h("div", { class: "add__open" }), addedBox = h("div", { class: "add__added" });
  const photoGroup = h("section", { class: "group add__group" }), handGroup = h("section", { class: "group add__group" }), foundBox = h("div");
  const listHead = h("h2", { class: "group__title", tabindex: "-1", id: SW.uid("list") }), count = h("span", { class: "mono add__count" });
  const empty = SW.empty({ icon: "spool", title: SW.t("add_empty"), level: 3 }), listBox = h("div", { class: "add__cards" }), previewBox = h("div");
  const vendorList = h("datalist", { id: "addVendors" }), ans = answer(), itemsBox = h("div", { class: "add__results" }), extras = h("div", { class: "add__extras" });
  ans.el.insertBefore(itemsBox, ans.code); ans.el.append(extras);

  const spoolsOf = (list = items) => list.reduce((n, it) => n + (Number.isInteger(Number(it.count)) && Number(it.count) > 0 ? Number(it.count) : 0), 0);
  const heldOf = (list) => spoolsOf(list) || list.length;
  const needsLook = (it) => missing(it).length > 0 || ["low", "medium"].some((l) => Object.values(it._levels).includes(l));
  const adopt = (it, read) => {
    const levels = it.confidence_levels || {};
    delete it.confidence_levels; delete it.confidence_filled;
    return Object.assign(it, { _id: it._id || nextId++, _key: newSaveId(), _levels: { ...levels }, _est: [...(it.estimates || [])], _fill: {}, _text: {}, _problems: {},
      _open: undefined, _read: !!read, _edited: false, _fact: colourFact(it) });
  };
  async function call(path, opts) {
    try { const r = await api(path, opts); if (hubDown) { hubDown = false; paintBar(); } return r; }
    catch (e) { if (e instanceof SW.HubError && e.unreachable) { hubDown = true; clearTimeout(hubTimer); hubTimer = setTimeout(() => { hubDown = false; paintBar(); }, 15000); paintBar(); } throw e; }
  }
  function firstBlock() {
    const needs = items.filter((it) => missing(it).length);
    if (needs.length) return { kind: "missing", it: needs[0], keys: missing(needs[0]), many: needs.length };
    for (const it of items) { const bad = invalid(it); if (bad.length) return { kind: "wrong", it, keys: bad }; }
    return null;
  }

  // ---- draft ----
  const noteField = SW.field({ type: "textarea", label: SW.t("add_note_label"), optional: true, placeholder: SW.t("add_note_placeholder"), max: 2000 });
  const noStorage = (on) => { lines.querySelector(".add__nostore")?.remove(); if (on) lines.append(Object.assign(addLine("warn", SW.t("add_draft_no_storage")), { className: "add__line add__nostore" })); };
  function paintBadge() {
    const a = document.querySelector('.nav__item[href="#add"]'); if (!a) return;
    const n = spoolsOf() + (pending ? heldOf(pending.items || []) : 0);
    a.querySelector(".nav__badge")?.remove();
    if (n > 0) { a.append(h("span", { class: "nav__badge", "aria-hidden": "true", textContent: String(n) })); a.setAttribute("aria-label", SW.t("nav_add_waiting", { count: n })); }
    else a.removeAttribute("aria-label");
  }
  const addedKeys = () => { const keys = draftStore.get(ADD_ADDED); return new Set(Array.isArray(keys) ? keys : []); };
  // A stored draft without the cards that any tab has added, or null
  function unsent(stored) {
    const d = cleanDraft(stored), done = addedKeys(); if (!d) return null;
    const left = d.items.filter((it) => !done.has(it._key));
    return left.length || !d.items.length ? { ...d, items: left } : null;
  }
  function save() {
    clearTimeout(saveTimer); if (!keeping) return;
    const done = addedKeys(), kept = items.filter((it) => !done.has(it._key));      // a card that another tab has added may still be shown here
    const note = noteField._control.value;
    if (!kept.length && (!note.trim() || (items.length && note === shared))) { if (wrote) draftStore.drop(slot); paintBadge(); return; }
    started = started || Date.now(); changedAt = Date.now();
    const ok = draftStore.put(JSON.stringify({ v: 1, tab: tabId, started, changed: changedAt, items: kept, note, readId, tag, found }), slot);
    if (ok && slot === ADD_DRAFT) draftStore.drop(ADD_NEW);
    wrote = wrote || ok; noStorage(!ok); paintBadge();
  }
  const saveSoon = () => { clearTimeout(saveTimer); saveTimer = setTimeout(save, 400); };
  const clearDraft = () => { started = 0; if (keeping) draftStore.drop(slot); paintBadge(); };
  function drawDraft() {
    draftBox.replaceChildren();
    if (!pending) return;
    draftBox.append(SW.banner({ kind: "info", inline: true, text: SW.t("add_draft_banner", { age: ageText(pending.changed || pending.started || Date.now()), count: heldOf(pending.items || []) }),
      actions: [SW.btn(SW.t("common_restore_them"), { cls: "btn--primary", run: restore }), SW.btn(SW.t("common_discard"), { run: discard })] }));
  }
  function restore() {
    if (working === "add") return;
    dropOffered(); if (!pending) return;
    const d = pending; pending = null; slot = ADD_DRAFT; draftBox.replaceChildren(); const mine = items; items = [];
    for (const raw of d.items || []) { if (open?.keys.includes(raw._key)) raw._save = open.id; else if (raw._save !== open?.id) delete raw._save; }
    for (const raw of d.items || []) items.push(Object.assign(raw, { _id: nextId++, _problems: {}, _levels: isObj(raw._levels) ? raw._levels : {}, _fill: isObj(raw._fill) ? raw._fill : {}, _text: isObj(raw._text) ? raw._text : {}, _est: Array.isArray(raw._est) ? raw._est : Array.isArray(raw.estimates) ? raw.estimates : [] }));
    items.push(...mine);
    listBox.replaceChildren(...items.map((it) => (cards.get(it._id) || addCard(it)).el));
    if (d.note && !noteField._control.value.includes(d.note)) noteField._control.value = [d.note, noteField._control.value].filter(Boolean).join("\n");
    if (d.note) shared = noteField._control.value;
    if (!found && !readId && !tag) { found = d.found || null; readId = d.readId || null; tag = d.tag || null; }
    started = d.started || Date.now();
    if (d.readId || d.found) draftBox.append(addLine("info", SW.t("add_draft_photos_not_kept")));
    drawFound(); drawList(); drawOpen(); changed(); save();
    SW.announce(SW.t("add_draft_banner", { age: ageText(d.changed || started), count: heldOf(d.items || []) }));
  }
  async function discard(e) {
    if (working === "add" || !pending) return;
    const ok = await SW.ask({ kind: "destructive", title: SW.t("home_draft_discard_title"), text: SW.t("add_draft_discard_body", { count: heldOf(pending.items || []) }),
      confirm: SW.t("common_discard"), cancel: SW.t("common_keep"), open: openHere, opener: e && e.currentTarget });
    if (!ok) return;
    pending = null; slot = ADD_DRAFT; draftStore.drop(); draftBox.replaceChildren(); paintBadge();
    SW.toast(SW.t("add_draft_discarded"));
    if (items.length || noteField._control.value) save();
  }

  // ---- the Add without an answer ----
  // It is sent again exactly as it was, until the Hub says how it ended. Its cards are marked with its id and cannot be edited.
  function drawOpen() {
    for (const it of items) cards.get(it._id).el.inert = !!open && it._save === open.id;
    openBox.replaceChildren();
    if (open) openBox.append(SW.banner({ kind: "warn", inline: true, text: SW.t("add_open_save"), actions: [SW.btn(SW.t("common_discard"), { run: discardOpen })] }));
  }
  function openNew(body) {
    const id = newSaveId();
    for (const it of items) it._save = id;
    open = { v: 1, id, count: spoolsOf(), keys: items.map((it) => it._key), body: { save_replay_v1: { ...body, save_id: id, save_sender: offered.save_sender } } };
    save(); noStorage(!draftStore.put(JSON.stringify(open), ADD_SENT)); drawOpen();
  }
  function closeOpen(id) {
    if (cleanSent(draftStore.get(ADD_SENT))?.id === id) draftStore.drop(ADD_SENT);
    for (const it of [...items, ...(pending?.items || [])]) if (it._save === id) delete it._save;
    if (open?.id === id) open = null;
    drawOpen(); save();
  }
  // The spools of this Add are saved: their cards go from every stored draft too, also from that of another tab or a closed one
  function dropSaved(id, keys) {
    draftStore.put(JSON.stringify([...addedKeys(), ...keys].slice(-ADD_ADDED_MAX)), ADD_ADDED);
    const isAdded = (it) => keys.includes(it._key) || (!!id && it._save === id);
    for (const place of [ADD_DRAFT, ADD_NEW]) {
      const d = draftStore.get(place), all = keyed(d), left = all.filter((it) => !isAdded(it));
      if (left.length === all.length) continue;
      if (left.length) draftStore.put(JSON.stringify({ ...d, items: left }), place); else draftStore.drop(place);
    }
    dropOffered(isAdded);
  }
  // The draft on offer loses the cards that were added since it was read
  function dropOffered(isAdded = () => false) {
    if (!pending) return;
    const done = addedKeys(), left = pending.items.filter((it) => !done.has(it._key) && !isAdded(it));
    if (left.length === pending.items.length) return;
    pending = left.length ? { ...pending, items: left } : null;
    drawDraft(); paintBadge();
  }
  // Did another tab only take added cards out of a draft? Then this tab goes on keeping its own
  function onlyAdded(e) {
    const keys = (text) => { try { return keyed(JSON.parse(text)).map((it) => it._key); } catch { return []; } };
    const was = keys(e.oldValue), now = keys(e.newValue), done = addedKeys();
    return now.length < was.length && now.every((k) => was.includes(k)) && was.every((k) => now.includes(k) || done.has(k));
  }
  // The draft on offer has cards of an Add that waits in another tab: when that tab changes the draft, the offer follows
  function followDraft() {
    if (!pending || !pending.items.some((it) => it._save)) return;
    pending = unsent(draftStore.get()); drawDraft(); paintBadge();
  }
  async function discardOpen(e) {
    if (working || !open) return;
    const { id } = open;
    if (await SW.ask({ kind: "destructive", title: SW.t("home_draft_discard_title"), text: SW.t("add_open_discard_body"), confirm: SW.t("common_discard"),
      cancel: SW.t("common_keep"), open: openHere, opener: e && e.currentTarget }) && !working) { closeOpen(id); paintBar(); }
  }

  function changed(it) {
    rev++;
    if (it) it._key = newSaveId();      // a changed card is another card: adding it leaves the card as it was in other drafts
    if (previewed) { if (working !== "add") { previewBox.replaceChildren(); memo = null; } edited = it ? it._id : null; }
    else if (working && it) edited = it._id;
    previewed = false; problemsShown = false; changedAt = Date.now();
    paintBar(); saveSoon(); paintBadge();
  }

  // ---- photos + Label Reader ----
  const takeIn = h("input", { type: "file", accept: "image/*", capture: "environment", hidden: true, "aria-labelledby": "add-take-label", on: { change: () => addFiles(takeIn) } });
  const pickIn = h("input", { type: "file", accept: "image/*", multiple: true, hidden: true, "aria-labelledby": "add-pick-label", on: { change: () => addFiles(pickIn) } });
  const takeBtn = SW.btn(SW.t("add_photos_take"), { icon: "camera", run: () => takeIn.click() }); takeBtn.id = "add-take-label";
  const pickBtn = SW.btn(SW.t("add_choose_photos"), { run: () => pickIn.click() }); pickBtn.id = "add-pick-label";
  const photoCount = h("span", { class: "add__photo-count mono" }), strip = h("div", { class: "add__strip" });
  const photoLimit = h("p", { class: "add__limit muted", id: SW.uid("limit"), hidden: true }), photoNote = h("p", { class: "add__line", "data-state": "warn", hidden: true });
  const readBtn = needsHub(SW.btn(SW.t("add_read_labels"), { run: read }), true), readBox = answer();
  noteField._control.addEventListener("input", saveSoon);
  if (AI) photoGroup.replaceChildren(h("header", { class: "group__head" }, h("h2", { class: "group__title", textContent: SW.t("add_group_photos") })),
    h("div", { class: "group__body" }, h("div", { class: "add__buttons" }, takeBtn, pickBtn, takeIn, pickIn), photoLimit, h("div", { class: "add__photos" }, strip, photoCount), photoNote, noteField, h("div", { class: "add__read" }, readBtn, readBox.el)));
  else photoGroup.replaceChildren(h("div", { class: "group__body" }, SW.banner({ kind: "info", inline: true, text: SW.t("home_label_reader_off") })));

  const readable = () => disabled(readBtn, photos.length ? null : SW.t("add_reason_photo_first"), () => takeBtn);
  function removePhoto(i) {
    const [p] = photos.splice(i, 1), drop = setTimeout(() => URL.revokeObjectURL(p.url), 11000);
    drawPhotos(i);
    SW.toast(SW.t("add_photos_removed"), "ok", { action: { label: SW.t("common_undo"), run: () => {
      clearTimeout(drop); if (photos.length < ADD_MAX_PHOTOS) { photos.splice(i, 0, p); drawPhotos(i); } else URL.revokeObjectURL(p.url);
    } } });
  }
  function drawPhotos(focusIndex) {
    const full = photos.length >= ADD_MAX_PHOTOS;
    strip.replaceChildren(...photos.map((p, i) => {
      const args = { number: i + 1, count: photos.length };
      return h("div", { class: "add__photo" }, h("button", { class: "add__thumb", type: "button", "aria-label": SW.t("add_photo_enlarge", args), on: { click: (e) => openPhotoSheet(photos, i, e.currentTarget, removePhoto) } },
        h("img", { src: p.url, alt: "" }), h("span", { class: "add__thumb-n mono", "aria-hidden": "true", textContent: String(i + 1) })),
      SW.iconBtn("close", SW.t("add_photo_remove", args), { run: () => removePhoto(i) }));
    }));
    photoCount.textContent = photos.length ? SW.t("add_photo_count", { count: photos.length, max: ADD_MAX_PHOTOS }) : "";
    for (const b of [takeBtn, pickBtn]) { if (full) { b.setAttribute("aria-disabled", "true"); b.setAttribute("aria-describedby", photoLimit.id); } else { b.removeAttribute("aria-disabled"); b.removeAttribute("aria-describedby"); } }
    photoLimit.hidden = !full; photoLimit.textContent = full ? SW.t("add_photo_limit", { count: ADD_MAX_PHOTOS }) : "";
    takeBtn.classList.toggle("btn--primary", !photos.length); readBtn.classList.toggle("btn--primary", photos.length > 0); readable();
    if (focusIndex != null) (strip.querySelectorAll(".add__photo .btn")[Math.min(focusIndex, photos.length - 1)] || takeBtn).focus();
  }
  async function addFiles(input) {
    const files = [...input.files]; input.value = ""; photoNote.hidden = true;
    SW.busy(pickBtn, SW.t("common_working")); SW.busy(takeBtn, SW.t("common_working"));
    const badNames = []; let skipped = 0;
    try {
      for (const f of files) {
        if (photos.length >= ADD_MAX_PHOTOS) { skipped++; continue; }
        try { const blob = await shrinkPhoto(f); photos.push({ blob, url: URL.createObjectURL(blob) }); drawPhotos(); } catch { badNames.push(f.name); }
      }
      if (badNames.length || skipped) {
        const msgs = [badNames.length ? SW.t("add_photo_unreadable", { name: badNames.join(", ") }) : "", skipped ? SW.t("add_photo_limit", { count: ADD_MAX_PHOTOS }) : ""].filter(Boolean).join(" ");
        photoNote.replaceChildren(SW.shape("s-triangle"), h("span", {}, msgs)); photoNote.hidden = false;
      }
    } finally { SW.idle(pickBtn); SW.idle(takeBtn); }
    drawPhotos(); saveSoon();
  }
  const drawFound = () => drawFoundSummary(foundBox, found, addLine, addGroup);
  async function read() {
    if (working) return;
    const old = items.filter((it) => it._read && !it._save);
    if (old.some((it) => it._edited) && !(await SW.ask({ kind: "confirm", title: SW.t("add_replace_title"), text: SW.t("add_replace_body", { count: old.filter((it) => it._edited).length }),
      confirm: SW.t("add_replace_confirm"), cancel: SW.t("add_replace_keep"), open: openHere, opener: readBtn }))) return;
    const fd = new FormData(); photos.forEach((p, i) => fd.append("photos", p.blob, `photo${i}.jpg`)); fd.append("hint", noteField._control.value);
    working = "read"; paintBar();
    await act(readBox, SW.t("add_reading", { count: photos.length }), async () => {
      let res;
      try { res = await call("read", { form: fd }); } catch (e) { if (e instanceof SW.HubError && e.status === 429) e.message = `${e.text("")} ${SW.t("add_daily_limit")}`; throw e; }
      for (const it of old) dropCard(it);
      items = items.filter((it) => !it._read || it._save); tag = res.tag || null; readId = res.read_id || null;
      const got = res.items.map((raw) => adopt({ price_per_kg: "", ...raw,
        ...Object.fromEntries(Object.entries(defaults).filter(([key]) => raw[key] == null || raw[key] === "")),
        location: (raw.sealed ?? defaults.sealed) ? SEALED : "" }, true)), eng = res.engine || {};
      found = { count: got.length, photos: photos.length, reader: eng.reader || res.reader, model: eng.model || (res.usage && res.usage.model) || "", tier: eng.tier || res.tier || "",
        rated: !!res.confidence_rated, summary: addSummary(got.map((it) => it._levels)), questions: res.questions || [], tag: res.tag || null, scale: res.scale || null,
        usage: res.usage || null, note: res.note || "", filled: got.length === 1 && got[0].gross != null };
      for (const it of got) { it._open = needsLook(it); items.push(it); addCard(it); }
      addedBox.replaceChildren(); drawFound(); drawList(); changed();
      readShare().then(() => { if (found) drawFound(); });
      return null;
    }, { button: readBtn, kept: true, busy: SW.t("common_reading"), again: read });
    working = null; paintBar(); readable();
  }

  // ---- by hand ----
  const searchField = SW.field({ type: "search", label: SW.t("add_search_label"), placeholder: SW.t("common_search_placeholder"), onSearch: (q) => find(q) });
  searchField.classList.add("add__search");
  searchField.querySelector(".field__box").append(needsHub(SW.iconBtn("search", SW.t("common_search"), { run: () => find(searchField._control.value.trim()) })));
  const findLine = resultLine(), findBox = h("div", { class: "add__finds" });
  const defaultsKey = "spoolwarden.intake.defaults";
  let defaults = {};
  try { defaults = intakeDefaults(draftStore.get(defaultsKey)); } catch { /* Invalid saved settings do not affect drafts. */ }
  const defaultsBox = h("details", { class: "add__details" }, h("summary", {}, SW.t("draft_defaults_title")));
  const defaultFields = {};
  for (const key of ["material", "count", "net"]) {
    const field = SW.field({ type: key === "material" ? "text" : "number", label: SW.t(ADD_LABEL[key]),
      optional: true, value: defaults[key] ?? "", decimal: key === "net" });
    defaultFields[key] = field._control;
    defaultsBox.append(field);
  }
  const sealedDefault = SW.toggle({ label: SW.t("common_still_sealed"), checked: defaults.sealed ?? true });
  defaultsBox.append(sealedDefault, SW.btn(SW.t("common_save_changes"), { run: () => {
    try {
      const next = intakeDefaults({ ...Object.fromEntries(Object.entries(defaultFields).map(([k, el]) => [k, el.value])),
        sealed: sealedDefault._control.checked });
      if (!draftStore.put(JSON.stringify(next), defaultsKey)) throw new Error(SW.t("add_draft_no_storage"));
      defaults = next; SW.toast(SW.t("common_saved"), "ok");
    } catch (e) { SW.toast(e.message, "bad"); }
  } }));
  const blankItem = product => newIntakeItem(defaults, product, SEALED);
  const newBtn = () => SW.btn(SW.t("add_new_filament"), { icon: "plus", run: () => addItem(blankItem()) });
  handGroup.replaceChildren(h("header", { class: "group__head" }, h("h2", { class: "group__title", textContent: SW.t("add_group_hand") })),
    h("div", { class: "group__body" }, searchField, findLine, findBox, h("div", {}, newBtn()), defaultsBox, vendorList));
  hubGroup(handGroup, () => foundAt);
  api("vendors").then((res) => { vendorTare = new Map(res.vendors.map((v) => [v.name.toLowerCase(), v.tare])); vendorList.replaceChildren(...res.vendors.map((v) => h("option", { value: v.name }))); if ([...cards.values()].map((c) => c.refill()).includes(true)) changed(); }).catch(() => {});
  function addItem(raw) {
    const it = adopt(raw, false); it._open = !!it.duplicate_product || needsLook(it); items.push(it); const c = addCard(it);
    addedBox.replaceChildren(); drawList(); changed(it); c.el.scrollIntoView({ behavior: "smooth", block: "start" }); c.el.focus({ preventScroll: true });
  }
  async function find(q) {
    if (isHubGone()) { pendingFind = true; return; }
    pendingFind = false; const stamp = ++findStamp;
    if (q.length < 2) { rows = []; findBox.replaceChildren(); clear(findLine); return; }
    searchField._busy(true); SW.announce(SW.t("common_searching"));
    try {
      const res = await call(`filaments?q=${encodeURIComponent(q)}&limit=${ADD_FIND_LIMIT}`);
      if (stamp !== findStamp) return;
      clear(findLine); foundAt = Date.now(); rows = res.filaments; more = !!res.has_more || (res.total != null && res.total > rows.length); page = 1; drawRows(false);
      if (!rows.length) SW.announce(SW.t("add_picker_none"));
    } catch (e) { if (stamp === findStamp) { if (isHubGone()) { pendingFind = true; clear(findLine); } else { rows = []; findBox.replaceChildren(); failed(findLine, e, () => find(q)); } } }
    finally { if (stamp === findStamp) searchField._busy(false); }
  }
  function drawRows(focus) {
    if (!rows.length) { findBox.replaceChildren(h("p", { class: "add__none" }, SW.t("add_picker_none") + " ", newBtn())); return; }
    const shownRows = rows.slice((page - 1) * ADD_PAGE, page * ADD_PAGE), kids = [];
    kids.push(h("ul", { class: "add__rows" }, ...shownRows.map((f) => h("li", {}, h("button", { class: "add__row", type: "button", on: { click: () => addItem(blankItem({ vendor: f.vendor, name: f.name, material: f.material, net: f.net, tare: f.tare, density: f.density, color_hex: f.color_hex || "", nozzle: f.nozzle, bed: f.bed, existing_filament_id: f.id, match: "existing filament" })) } },
      SW.swatch(addHex(f.color_hex)), h("span", { class: "add__row-text" }, h("b", { textContent: [f.vendor || SW.t("add_row_no_brand"), f.name].join(" ") }), h("span", { class: "muted", textContent: SW.t("add_row_detail", { material: f.material || "?", net: f.net ?? "?", count: f.spools }) })),
      h("span", { class: "add__row-id mono", textContent: SW.t("common_filament_number", { id: f.id }) }), h("span", { class: "sr", textContent: SW.t("a11y_swatch", { hex: addHex(f.color_hex) || SW.t("common_no_colour") }) }))))));
    if (rows.length > ADD_PAGE) kids.push(SW.pager({ from: (page - 1) * ADD_PAGE + 1, to: Math.min(rows.length, page * ADD_PAGE), total: rows.length, page, pages: Math.ceil(rows.length / ADD_PAGE), go: (p) => { page = p; drawRows(true); } }));
    if (more) kids.push(h("p", { class: "muted", textContent: SW.t("add_results_cut", { count: rows.length }) }));
    findBox.replaceChildren(...kids); if (focus) findBox.querySelector(".add__row")?.focus();
  }

  // ---- cards + bar + submit ----
  function drawList() { count.textContent = items.length ? String(spoolsOf()) : ""; empty.hidden = items.length > 0; listBox.hidden = !items.length; paintBar(); }
  const addCard = (it) => { const c = buildAddCard(it, { getVendorTare: () => vendorTare, needsLook, line: addLine, saveSoon, changed, removeItem }); cards.set(it._id, c); listBox.append(c.el); return c; };
  const dropCard = (it) => { const c = cards.get(it._id); if (c) { c.unwatch(); c.el.remove(); cards.delete(it._id); } };
  function removeItem(it) {
    if (working === "add") return;
    const at = items.indexOf(it), c = cards.get(it._id);
    items.splice(at, 1); c.unwatch(); c.el.remove(); cards.delete(it._id); drawList(); changed(); listHead.focus(); offerUndo(it, at, c);
  }
  function offerUndo(it, at, c) {
    SW.toast(SW.t("add_review_removed"), "ok", { action: { label: SW.t("common_undo"), run: () => {
      if (working === "add") { deferred.push({ it, at, c }); return; }
      if (items.includes(it)) return;
      const to = Math.min(at, items.length); items.splice(to, 0, it); cards.set(it._id, c); c.watch(); listBox.insertBefore(c.el, listBox.children[to] || null); drawList(); changed();
    } } });
  }
  const barText = h("p", { class: "add__bar-text", id: SW.uid("bar") });
  const barBtn = h("button", { class: "btn btn--primary add__bar-btn", type: "button", "aria-describedby": barText.id, on: { click: () => (previewed && !working ? submit(false) : submit(true)) } }, SW.t("common_preview"));
  needsHub(barBtn, true); barBtn._repaint = () => paintBar();
  const bar = h("div", { class: "add__bar" }, barText, barBtn);
  const toCheck = () => items.reduce((n, it) => n + ADD_RATED.filter((k) => it._levels[k] === "low" || it._levels[k] === "medium").length, 0);
  function paintBar() {
    const n = spoolsOf(), block = items.length ? firstBlock() : null;
    let text, label = SW.t("common_preview"), off = false, plain = false;
    if (working === "read") { text = SW.t("add_wait_reader"); off = true; }
    else if (open && !working) { text = SW.t(hubDown ? "add_bar_offline" : "add_open_save"); label = SW.t("common_try_again"); off = hubDown; }
    else if (!items.length) { text = SW.t("add_bar_empty"); off = true; }
    else if (block) {
      const num = items.indexOf(block.it) + 1;
      if (block.kind === "missing") text = block.many > 1 ? SW.t("add_bar_missing_many", { count: block.many, number: num }) : SW.t("add_bar_missing", { number: num, fields: block.keys.map((k) => SW.t(ADD_LABEL[k])).join(", ") });
      else { const k = block.keys[0]; text = ["net", "tare", "gross"].includes(k) && wrong(block.it, k) !== SW.t("add_card_grams_plain") ? SW.t("add_bar_invalid", { number: num, field: SW.t(ADD_LABEL[k]) }) : SW.t("add_bar_field_error", { number: num, field: SW.t(ADD_LABEL[k]), message: wrong(block.it, k) }); }
      off = true;
    } else if (hubDown) { text = SW.t("add_bar_offline"); off = true; }
    else if (working === "preview") text = SW.t("add_preview_checking");
    else if (working === "add") text = SW.t("add_preview_adding");
    else if (problemsShown) text = SW.t("add_bar_problems");
    else if (previewed) { text = SW.t("add_bar_previewed", { count: n }); label = SW.t("add_preview_add", { count: n }); plain = true; }
    else if (edited && cards.has(edited)) text = SW.t("add_bar_changed", { number: items.findIndex((it) => it._id === edited) + 1 });
    else { text = SW.t("add_bar_ready", { count: n }); plain = true; }
    const check = toCheck();
    if (check && (plain || previewed)) text = `${SW.t("add_bar_to_check", { count: check })} · ${text}`;
    barText.textContent = text; if (barBtn.getAttribute("aria-busy") !== "true") barBtn.textContent = label;
    barBtn._blocker = off && block ? () => { const c = cards.get(block.it._id); c.open(true); c.showErrors(); return c.control(block.keys[0]); } : null;
    barBtn._reason = off ? barText : null;
    if (off || working) barBtn.setAttribute("aria-disabled", "true"); else barBtn.removeAttribute("aria-disabled");
  }
  const drawResults = (list) => itemsBox.replaceChildren(...list.map((r) => {
    const where = (r.placements || []).map((p) => (r.placements.length > 1 ? SW.t("add_preview_placement", { spools: p.spools, location: p.location }) : p.location)).join(", ") || r.location;
    return h("p", { class: "add__result-row" }, h("b", { textContent: [r.vendor, r.name].join(" ") }), " · ",
      r.filament === "new" ? SW.t("add_new_filament") : SW.t("add_existing_filament", { id: SW.t("common_filament_number", { id: r.filament_id }) }), " · ",
      SW.t("add_review_summary_spools", { count: r.spools }), " · ", r.opened ? SW.t("add_preview_opened") : SW.t("common_sealed"), " · ", where,
      r.new_vendor ? [" · ", SW.t("add_preview_new_vendor")] : null);
  }));
  function showProblems(list) {
    const by = new Map(); for (const p of list) { const it = items[p.item]; if (it) by.set(it, [...(by.get(it) || []), p]); }
    for (const it of items) cards.get(it._id).problems(by.get(it) || []);
    const first = items.find((it) => by.has(it));
    if (first) { const c = cards.get(first._id); c.open(true); const key = by.get(first)[0].field; (c.control(key) || c.el).focus(); }
    problemsShown = true;
  }
  const shown = (r) => { memo = r; return r; };
  function everything(sent) {
    for (const it of sent) dropCard(it);
    items = items.filter((it) => !sent.includes(it)); previewed = false; problemsShown = false; edited = null;
    if (items.length) { drawList(); paintBar(); save(); return; }
    tag = null; readId = null; found = null; photos.splice(0).forEach((p) => URL.revokeObjectURL(p.url));
    noteField._control.value = ""; searchField._control.value = ""; rows = []; findBox.replaceChildren(); clear(findLine);
    drawFound(); drawPhotos(); drawList(); clearDraft();
  }
  const withoutTag = () => SW.btn(SW.t("add_without_tag"), { run: () => {
    if (working) return;
    tag = null; if (found) found.tag = null; extras.replaceChildren(); drawFound(); changed(); submit(true);
  } });
  async function submit(dry) {
    if (working || barBtn.getAttribute("aria-disabled") === "true") return;
    open = open || cleanSent(draftStore.get(ADD_SENT));      // another tab's counts too: one Add at a time
    const again = open; if (again) dry = false;
    working = dry ? "preview" : "add"; edited = null; previewed = false; paintBar();
    ans.code.replaceChildren(); itemsBox.replaceChildren(); extras.replaceChildren();
    const mine = addGroup(dry ? SW.t("add_preview_title") : SW.t("common_add"), dry ? h("p", { class: "add__sub muted", textContent: SW.t("add_preview_nothing_saved") }) : null, ans.el), sent = rev;
    previewBox.replaceChildren(mine);
    for (const part of [inputs, foundBox, listGroup, draftBox, openBox]) part.inert = !dry;
    const n = again ? again.count : spoolsOf(), sentItems = items.filter((it) => !again || it._save === again.id || again.keys.includes(it._key));
    try {
      await act(ans, dry ? SW.t("add_preview_checking") : SW.t("add_preview_adding"), async () => {
        let res;
        const plain = { items: items.map(wire), dry_run: dry, link_tag: tag ? tag.nfc_id : null, read_id: readId };
        if (!dry && !again && offered?.save_replay_v1 === true) openNew(plain);
        const save = open, body = save ? save.body : plain, link = (save ? body.save_replay_v1 : plain).link_tag;
        try {
          res = await call("add", { body });
          if (save && !res.spool_ids?.length) throw new SW.HubError({ message: SW.t("add_open_save") });
        } catch (e) {
          const state = save && e instanceof SW.HubError ? e.data?.save_state : null;      // none: nothing saved; over: not to be sent again
          if (save && state !== "none" && state !== "over") throw e;      // no final answer: it stays as it is
          if (save) { closeOpen(save.id); if (state === "over") throw e; }
          if (link && e instanceof SW.HubError && e.status === 409) extras.append(withoutTag());
          if (e instanceof SW.HubError && e.data && Array.isArray(e.data.problems)) { if (rev !== sent) { previewBox.replaceChildren(); memo = null; return null; } showProblems(e.data.problems); return shown({ kind: "bad", text: SW.t(dry ? "add_summary_error_preview" : "add_summary_error_change") }); }
          if (e instanceof SW.HubError && e.status === 409) e.message = `${e.text("")} ${SW.t("add_tag_conflict")}`; throw e;
        }
        if (res.exit_code) { previewed = false; problemsShown = true; return shown({ kind: "bad", text: SW.t(dry ? "add_summary_error_preview" : "add_summary_error_change"), code: res.output }); }
        if (dry) {
          offered = res;
          if (rev !== sent) { previewBox.replaceChildren(); memo = null; return null; }
          previewed = true; problemsShown = false;
          for (const it of items) { const c = cards.get(it._id); c.problems([]); c.place(""); }
          drawResults(res.items || []);
          for (const r of res.items || []) { const it = items[r.index]; if (it && !it.location) cards.get(it._id).place(whereAndWhy(r, it)); }
          if (res.tag_text) extras.append(addLine("warn", res.tag_text), withoutTag());      // the Add itself would be refused
          return shown({ text: SW.t("add_summary_preview_ok"), code: res.output });
        }
        const ids = res.spool_ids || [], made = new Set((res.items || []).filter((r) => r.filament === "new").map((r, i) => r.filament_id ?? "row" + i)).size;      // new products, not rows: rows of one new product share its id
        previewBox.replaceChildren(); addedBox.replaceChildren(mine);
        mine.querySelector(".group__title").textContent = SW.t("add_done_title"); mine.querySelector(".add__sub")?.remove();
        dropSaved(save?.id, [...(save ? save.keys : []), ...sentItems.map((it) => it._key)]);
        if (!save || sentItems.length) everything(sentItems);
        if (save) closeOpen(save.id);
        refreshStorage(); SW.toast(SW.t("add_added_toast", { count: ids.length || n }));
        if (res.tag_text) extras.append(addLine("warn", res.tag_text));
        if (res.finishing) extras.append(addLine("info", SW.t("save_finishing")));
        if (HISTORY && res.history_id) extras.append(SW.btn(SW.t("add_added_check_recent"), { run: () => { location.hash = "#recent/" + encodeURIComponent(res.history_id); } }));
        if (made || !res.items) extras.append(h("p", {}, made ? SW.t("add_added_new_filaments", { count: made }) : null), SW.btn(SW.t("add_added_set_up_presets"), { run: () => { location.hash = "#presets"; } }));
        mine.scrollIntoView({ behavior: "smooth", block: "start" });
        return shown({ text: ids.length ? SW.t("add_summary_added", { count: ids.length, ids: ids.join(", ") }) : SW.t("add_done_none"), code: res.output });
      }, { button: barBtn, busy: dry ? SW.t("common_checking") : SW.t("common_adding"), again: () => submit(true) });
    } finally {
      working = null; paintBar(); for (const part of [inputs, foundBox, listGroup, draftBox, openBox]) part.inert = false;
      for (const d of deferred.splice(0)) offerUndo(d.it, d.at, d.c);
      if (previewBox.firstElementChild) previewBox.firstElementChild.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  const intro = h("p", { class: "muted add__intro", textContent: SW.t("add_intro") });
  const inputs = h("div", { class: "add__inputs" }, ...(AI ? [photoGroup, handGroup] : [handGroup, photoGroup]));
  const listGroup = h("section", { class: "group add__group", "aria-labelledby": listHead.id }, h("header", { class: "group__head" }, listHead), h("div", { class: "group__body" }, empty, listBox));
  listHead.replaceChildren(SW.t("add_group_list"), " ", count);
  const el = h("section", { class: "add hidden" }, intro, lines, openBox, draftBox, addedBox, inputs, foundBox, listGroup, previewBox, bar);
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") save(); });
  window.addEventListener("pagehide", save);
  window.addEventListener("storage", (e) => { if ((e.key !== ADD_DRAFT && e.key !== ADD_NEW) || e.storageArea !== localStorage || !keeping || onlyAdded(e)) return; keeping = false; lines.append(Object.assign(addLine("warn", SW.t("add_draft_other_tab")), { className: "add__line add__other" })); });
  window.addEventListener("storage", (e) => { if (e.key === ADD_ADDED && e.storageArea === localStorage) dropOffered(); });
  window.addEventListener("storage", (e) => { if ([ADD_DRAFT, ADD_SENT].includes(e.key) && e.storageArea === localStorage) followDraft(); });
  window.addEventListener("storage", (e) => {      // an Add of another tab; this tab's own one waits for its own answer
    if (e.key !== ADD_SENT || e.storageArea !== localStorage || working || items.some((it) => it._save)) return;
    open = cleanSent(draftStore.get(ADD_SENT)); drawOpen(); paintBar();
  });
  window.addEventListener("online", () => { if (hubDown) { hubDown = false; paintBar(); } });
  hubBack.push(() => { if (pendingFind) { searchField._cancel(); find(searchField._control.value.trim()); } if (hubDown) { clearTimeout(hubTimer); hubDown = false; paintBar(); } });
  if (!draftStore.works()) noStorage(true);
  const stored = draftStore.get(); pending = unsent(stored);
  if (!pending && !(isObj(stored) && stored.v === 1 && Array.isArray(stored.items) && stored.items.length)) draftStore.drop();
  const extra = unsent(draftStore.get(ADD_NEW));
  if (extra) {
    pending = pending ? { ...pending, items: [...pending.items, ...extra.items], note: [pending.note, extra.note].filter(Boolean).join("\n"), changed: extra.changed || pending.changed, found: extra.found || pending.found, readId: extra.readId || pending.readId, tag: extra.tag || pending.tag } : extra;
    if (draftStore.put(JSON.stringify(pending))) draftStore.drop(ADD_NEW);
  } else draftStore.drop(ADD_NEW);
  if (pending) slot = ADD_NEW;
  open = cleanSent(draftStore.get(ADD_SENT));
  drawDraft(); drawOpen(); drawPhotos(); drawList(); paintBar(); setTimeout(paintBadge, 0);
  return { el, duplicate(record) {
    const product = duplicateProduct(record);
    if (!product || working) return false;
    addItem(blankItem(product));
    return true;
  }, enter: () => { refreshStorage(); if (memo && !ans.line.dataset.state) SW.result(ans.line, memo.kind || "ok", memo.text); } };
}
