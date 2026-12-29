// The Settings section's Storage locations group.
import { h, api, needCode, theCode, hubText, lostAnswer } from "./setup_core.js";
import { hubCanExport } from "./setup_history.js";
import { callLoadGroup, setGroup } from "./setup_settings_ui.js";
import { stCsvItem, stOpenCsvImport } from "./setup_storage_csv.js";

const SW = globalThis.SW;

// A completed write belongs to the view and lock session that submitted it.
let view = 0;
export function invalidateStorageSave() {
  ++view;
  const result = document.querySelector('#set-storage > .group__foot .result[data-state="ok"]');
  if (result) SW.result(result, null);
}
globalThis.addEventListener("hashchange", invalidateStorageSave);
document.addEventListener("sw:lock", (e) => { if (e.detail === "locked") invalidateStorageSave(); });

export async function loadStorage() {
  const form = document.getElementById("set-storage"), started = view;
  const fresh = await api("settings/storage");
  // A newer save or import may have mounted a clean form while this quiet read was in flight.
  if (form && (form !== document.getElementById("set-storage") || started !== view || form.querySelector(".storage__form"))) throw new Error("Superseded storage read");
  return fresh;
}
const previewStorage = (list) => api("settings/storage/preview", { locations: list });
const ST_JOB_PAUSE_MS = 600;   // the pause before each question about the rename job
const ST_JOB_POLLS = 400;      // how often the rename job is asked about (so about four minutes) before the page gives up waiting
const ST_JOB_ASK_MS = 30000;   // a question without an answer uses up at most this much of that patience: the transport's own limit

// The write before this read is finished: a read that fails is reported beside it, never as a failed write.
async function readSaved() {
  // Not the transport's own sentence for no answer: it ends with "try again", and here the page has to be reloaded.
  try { return await api("settings/storage"); } catch (e) { return { unread: e.unreachable ? SW.t("storage_read_no_answer") : hubText(e.message) }; }
}

// The Hub took the save, but the page cannot say how it ended. `refused`: the Hub answered, and declined to say.
const unknownEnd = (text, refused = false) => Object.assign(new Error(text), { unknown: true, refused });

// The job stopped, perhaps half-way: the Hub may already compare with another list than the one this page has.
const jobFailed = (text) => Object.assign(new Error(text), { jobFailed: true });

// The page names the job of its save itself, so that it knows the name even when the answer to the save is lost.
// crypto.randomUUID is missing on a Hub page without HTTPS; getRandomValues is not.
const newJobId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");

async function saveStorage(list, baseline, waiting) {
  const id = newJobId();
  let r = null;
  try { r = await api("settings/storage", { locations: list, base_locations: JSON.parse(baseline), job_id: id, code: theCode() }); } catch (e) {
    if (SW.isUnconfirmed(e)) throw unknownEnd(SW.unconfirmedText(e));    // it may be stored: never "not saved"
    if (!lostAnswer(e)) throw e;
    waiting(true);
  }
  if (r && r.saved !== false) return r;
  let lost = !r;
  for (let polls = 0; polls < ST_JOB_POLLS; polls++) {
    await new Promise((done) => setTimeout(done, ST_JOB_PAUSE_MS));
    const asked = Date.now();
    let j;
    try { j = await api("settings/storage/job"); } catch (e) {
      if (lostAnswer(e) || (!e.locked && e.status >= 500)) {
        polls += Math.floor(Math.min(Date.now() - asked, ST_JOB_ASK_MS) / ST_JOB_PAUSE_MS);
        if (!lost) waiting(true);
        lost = true;
        continue;
      }
      // The shared transport rejects job replies with an error even when polling succeeded.
      if (e.data?.state !== "failed") {
        // Never pass `locked` on: the form would send the whole save again after the unlock.
        if (e.locked) SW.setLock("locked");
        const why = e.status === 401 && e.data?.login_required ? SW.t("ent_signin_session_expired") : hubText(e.message);
        throw unknownEnd([why, SW.t("storage_result_unknown")].join(" "), true);
      }
      j = e.data;
    }
    if (lost) waiting(false);
    lost = false;
    // The Hub keeps only the newest job. Another id, or none (a save without a job, a restarted Hub), says nothing about this save.
    // But a failure without an id is about a recorded rename that is not finished: true for every page, whoever began it.
    if (j.id !== id) throw unknownEnd([j.state === "failed" && !j.id ? j.error : null, SW.t("storage_result_unknown")].filter(Boolean).join(" "));
    if (j.state === "done") return { ...(await readSaved()), text: j.text || "" };
    if (j.state === "failed" && j.code === "datastore_refused") {
      throw jobFailed([j.message, j.reason, j.action].filter(Boolean).join(" "));
    }
    if (j.state === "failed") throw jobFailed(j.error || j.text || SW.t("common_hub_no_answer"));
  }
  throw unknownEnd(SW.t(lost ? "storage_result_unknown" : "storage_job_waited"));
}

function stFull(r) {
  if (r.used === null) return SW.t("common_unknown");
  const used = r.used || 0;
  if (r.type === "containers") return SW.t("storage_used_containers", { used, count: r.count || 0 });
  return r.limit ? SW.t("storage_used_limit", { used, limit: r.limit }) : SW.t("storage_used_plain", { count: used });
}

const stTakesText = (r) => (r.fill === "any" ? SW.t("storage_fill_any") : r.fill === "materials" ? (r.materials || []).join(", ") : SW.t("storage_takes_none"));
const stPayload = (rows) => rows.map((r) => ({
  id: r.id || null, name: r.name, type: r.type, limit: r.type === "bulk" ? r.limit : null,
  count: r.type === "containers" ? r.count : null, fill: r.fill, materials: r.fill === "materials" ? r.materials : [],
  overflow: !!r.overflow, default_overflow: !!r.default_overflow, sealed: !!r.sealed,
}));
const stWhole = (v, min, max) => /^\d+$/.test(v.trim()) && +v >= min && +v <= max;
const stNames = (list) => new Intl.ListFormat(document.documentElement.lang || "en", { style: "long", type: "conjunction" }).format(list);
const stRelabel = (b, label) => { b.setAttribute("aria-label", label); const tip = b.querySelector(".tooltip"); if (tip) tip.textContent = label; };
const STORAGE_NOTICES = { converted: ["info", "storage_notice_converted"], default_overflow_no_limit: ["warn", "storage_notice_default_overflow_no_limit"] };

function inventoryReview(kind) {
  if (kind !== "unverified" && kind !== "mismatch") return null;
  const message = kind === "mismatch" ? SW.t("storage_error_inventory_mismatch") : SW.t("storage_error_inventory_identity");
  return { message, reason: SW.t("storage_error_rename_unfinished"), action: SW.t("storage_fix_review_inventory") };
}

const refusalText = ({ message, reason, action }) => [message, reason, action].filter(Boolean).join(" ");

function paintPanelNodes(panel, notices, panelData) {
  const join = SW.t("storage_panel_join");
  panel.replaceChildren(...[...(panelData.order_by_material || []).map((m) => SW.t("storage_panel_line", { material: m.material, places: m.locations.join(join) })),
    SW.t("storage_panel_line", { material: SW.t("storage_panel_everything_else"), places: (panelData.everything_else || []).join(join) })].map((t1) => h("li", { textContent: t1 })));
  const list = (panelData.notices || []).filter((n) => STORAGE_NOTICES[n.code]).map((n) => {
    const b = SW.banner({ kind: STORAGE_NOTICES[n.code][0], inline: true, text: SW.t(STORAGE_NOTICES[n.code][1]) });
    b.dataset.notice = n.code;
    return b;
  });
  if (panelData.counts_refusal) {
    const refusal = inventoryReview(panelData.counts_refusal.inventory_reason) ?? panelData.counts_refusal;
    const b = SW.banner({ kind: "bad", inline: true, late: true, title: SW.t("status_failed"),
      text: refusalText(refusal) });
    b.dataset.notice = "datastore_refused";
    list.push(b);
  } else if (panelData.counts_unavailable) {
    const b = SW.banner({ kind: "warn", inline: true, text: SW.t("common_spoolman_unreachable") });
    b.dataset.notice = "spoolman_unreachable";
    list.push(b);
  }
  // The list has the new names already, so without this the page would look finished. The refusal above says it itself.
  if (panelData.rename_unfinished && !panelData.counts_refusal?.inventory_reason) {
    const fix = panelData.rename_unfinished === "review" ? "storage_fix_review_inventory" : "storage_fix_rename_unfinished";
    const b = SW.banner({ kind: "warn", inline: true, text: [SW.t("storage_error_rename_unfinished"), SW.t(fix)].join(" ") });
    b.dataset.notice = "rename_unfinished";
    list.push(b);
  }
  notices.replaceChildren(...list);
}

function buildEditorForm(cur, isNew, key, id, fixed) {
  const f = {
    name: SW.field({ name: "name", label: SW.t("storage_field_name"), value: cur.name, max: 100 }),
    type: SW.segmented({ legend: SW.t("storage_field_type"), name: "type", value: cur.type, cls: "storage__type-choice",
      options: [["bulk", "storage_type_bulk"], ["containers", "storage_type_containers"]].map(([value, k]) => ({ value, label: SW.t(k), disabled: fixed && value !== cur.type })) }),
    limit: SW.field({ name: "limit", type: "number", mono: true, optional: true, label: SW.t("storage_field_limit"), hint: SW.t("storage_field_limit_hint"), value: cur.limit == null ? "" : cur.limit }),
    count: SW.field({ name: "count", type: "number", mono: true, label: SW.t("storage_field_count"), value: cur.count == null ? "" : cur.count }),
    materials: SW.field({ name: "materials", label: SW.t("storage_field_materials"), hint: SW.t("storage_field_materials_hint"), value: cur.materials.join(", ") }),
  };
  const hint = h("p", { class: "field__hint storage__typehint" });
  const fillEl = h("fieldset", { class: "storage__fill" }, h("legend", { class: "field__label", textContent: SW.t("storage_field_fill") }),
    ...["none", "any", "materials"].map((value) => h("label", { class: "check" }, h("input", { class: "check__input", type: "radio", name: "fill", value, checked: cur.fill === value }),
      h("span", { class: "check__label", textContent: SW.t("storage_fill_" + value) }))));
  const anyHint = h("p", { class: "field__hint storage__anyhint", textContent: SW.t("storage_fill_any_overflow_hint") });
  const over = SW.check({ name: "overflow", label: SW.t("storage_field_overflow"), desc: SW.t("storage_field_overflow_hint"), checked: !!cur.overflow });
  f.overflow = h("div", { class: "field storage__overflow" }, over, h("p", { class: "field__error", id: id + "-overflow-error", hidden: true }));
  Object.assign(f.overflow, { _control: over._control, _error: f.overflow.lastChild });
  const typeNote = fixed ? h("p", { class: "field__hint storage__fixed", textContent: SW.t("storage_error_type_fixed") }) : null;
  const result = h("p", { class: "result", role: "status" });
  const submit = h("button", { class: "btn btn--primary", type: "submit", textContent: SW.t(isNew ? "storage_add_submit" : "storage_save_location") });
  const region = h("section", { class: "detail storage__detail", id, "aria-labelledby": id + "-title", hidden: true });
  const cancel = SW.btn(SW.t("common_cancel"), { cls: "btn--ghost", run: () => SW.closeDetail(region) });
  const form = h("form", { class: "storage__form", novalidate: true },
    h("header", { class: "detail__head" }, SW.iconBtn("chevron", SW.t("detail_back", { name: SW.t("settings_group_storage") }), { cls: "detail__back" }),
      h("h2", { class: "detail__title group__title", id: id + "-title", tabindex: "-1", textContent: isNew ? SW.t("storage_add_location") : cur.name }),
      SW.iconBtn("close", SW.t("detail_close", { name: isNew ? SW.t("storage_add_location") : cur.name }), { cls: "detail__close" })),
    h("div", { class: "detail__body" }, h("div", { class: "detail__section" }, f.name, f.type, hint, typeNote),
      h("div", { class: "detail__section" }, f.limit, f.count, fillEl, anyHint, f.materials, f.overflow)),
    h("div", { class: "group__foot" }, result, cancel, submit));
  region.append(form);
  return { f, hint, anyHint, result, form, region };
}

function makeEditorChecks(form, cur, others) {
  const val = (name) => form.elements[name];
  const typeNow = () => val("type").value, fillNow = () => val("fill").value;
  const materialsNow = () => [...new Map(val("materials").value.split(",").map((s) => s.trim()).filter(Boolean).map((s) => [s.toLowerCase(), s])).values()];
  return {
    val, typeNow, fillNow, materialsNow,
    check: {
      name: () => {
        const name = val("name").value.trim();
        const clash = typeNow() === "bulk" && others().flatMap((r) => (r.containers || []).map((c) => ({ c, r }))).find((x) => x.c.name.toLowerCase() === name.toLowerCase());
        if (name && clash) return SW.t("storage_error_container_name", { name, set: clash.r.name });
        return !name ? SW.t("storage_error_name") : others().some((r) => r.name.trim().toLowerCase() === name.toLowerCase()) ? SW.t("storage_error_name_taken", { name }) : null;
      },
      limit: () => (typeNow() !== "bulk" || !val("limit").value.trim() || stWhole(val("limit").value, 1, 9999) ? null : SW.t("storage_error_whole")),
      count: () => {
        if (typeNow() !== "containers") return null;
        if (!stWhole(val("count").value, 1, 999)) return SW.t("storage_error_whole");
        const n = +val("count").value, used = (cur.containers || []).filter((c) => c.taken), high = Math.max(0, ...used.map((c) => c.number));
        const over = used.filter((c) => c.number > n);
        if (!over.length) return null;
        return over.length === 1 ? SW.t("storage_error_container_in_use", { name: over[0].name, least: high }) : SW.t("storage_error_containers_in_use", { names: stNames(over.map((c) => c.name)), least: high });
      },
      materials: () => (fillNow() !== "materials" || materialsNow().length ? null : SW.t("storage_error_materials")),
      overflow: () => (typeNow() === "bulk" && cur.default_overflow && !val("overflow").checked ? SW.t("storage_error_remove_default_overflow") : null),
    },
  };
}

export function storageGroup({ st }) {
  let rows = st.locations.slice().sort((a, b) => a.position - b.position).map((l) => ({ ...l, materials: (l.materials || []).slice(), _key: l.id }));
  const baseline = JSON.stringify(stPayload(rows));
  const reload = SW.btn(SW.t("restart_reload"), { run: () => location.reload() });
  reload.hidden = true;
  const behind = h("div", { hidden: true });       // says that the Hub has a newer list than this form
  let tooOld = null;                 // why the baseline cannot be used for another save: the text that refuses it
  let settledValue = baseline;       // the list without a draft: the list read, or the one saved last
  let newKeys = 0, panelData = st, previewing = 0, timer = 0;
  const items = new Map();
  const input = h("input", { type: "hidden", name: "locations", value: baseline });
  Object.defineProperty(input, "labels", { value: [] });
  const panel = h("ul", { class: "storage__places" }), notices = h("div", { class: "storage__notices" });
  const table = h("div", { class: "coll coll--storage", role: "table", "aria-label": SW.t("settings_storage_locations") },
    h("div", { class: "coll__head", role: "rowgroup" }, h("div", { class: "coll__row", role: "row" },
      ...[["title", "settings_storage_col_location"], ["full", "settings_storage_col_full"], ["takes", "settings_storage_col_takes"]]
        .map(([col, key]) => h("div", { class: "coll__cell", role: "columnheader", "data-col": col, "data-prio": 1, textContent: SW.t(key) })),
      h("div", { class: "coll__cell", role: "columnheader", "data-col": "actions" }, h("span", { class: "sr", textContent: SW.t("common_actions") })))));
  const add = SW.btn(SW.t("storage_add_location"), { cls: "btn--primary", icon: "plus", run: (e) => openEditor(null, e.currentTarget) });
  const barMore = SW.iconBtn("more", SW.t("common_more_actions_for", { name: SW.t("settings_storage_locations") }), { cls: "storage__barmore" });
  SW.menu(barMore, () => [
    ...(hubCanExport("locations") ? [stCsvItem()] : []),
    { label: SW.t("csv_import_menu"), icon: "upload", action: "import-csv", run: () => needCode(() => stOpenCsvImport({
      kind: "locations", opener: barMore,
      onDone: async () => {
        // A running save comes first: until it ends, nobody can say which list this page needs. It may bring the list itself.
        try { await saving; } catch { /* the save says it */ }
        if (!el.isConnected || tooOld) return;
        const fresh = await readSaved(), imported = SW.t("storage_import_saved");
        if (fresh.unread) keepOldList(imported, "storage_list_unread", { reason: fresh.unread });
        else adopt(fresh, settledValue, imported);
      },
      onLost: () => {
        tooOld = SW.t("storage_import_unknown");
        showBehind(tooOld);
      },
    })) },
  ], { label: SW.t("common_actions_for", { name: SW.t("settings_storage_locations") }) });
  const el = setGroup("storage", { desc: SW.t("settings_storage_desc"), save: SW.t("settings_storage_save"), body: [
    h("div", { class: "storage__bar" }, h("h3", { class: "settings__heading", textContent: SW.t("settings_storage_locations") }), h("div", { class: "actions" }, add, barMore)),
    table, notices, behind, reload,
    h("section", { class: "storage__panel", "aria-labelledby": "storage-panel-title" },
      h("h3", { class: "settings__heading", id: "storage-panel-title", textContent: SW.t("storage_panel_title") }), panel),
    input,
  ] });
  const cell = (col, key, ...kids) => h("div", { class: "coll__cell", role: "cell", "data-col": col, "data-prio": 1 },
    key ? h("span", { class: "coll__key", "aria-hidden": "true", textContent: SW.t(key) }) : null, ...kids);
  const rowOf = (key) => rows.find((r) => r._key === key);
  const build = (row) => {
    const v = { pos: h("span", { class: "storage__pos mono" }), name: h("span", { class: "coll__title-text storage__name" }), type: h("span", { class: "coll__sub storage__type" }),
      clash: h("span", { class: "storage__clash" }), badges: h("span", { class: "storage__badges" }), errors: h("span", { class: "storage__errors", role: "status" }), full: h("span", { class: "storage__text" }), takes: h("span", { class: "storage__text" }) };
    v.edit = SW.btn(SW.t("common_edit"), { run: (e) => openEditor(rowOf(row._key), e.currentTarget) });
    v.up = SW.iconBtn("chevron", "", { cls: "storage__move storage__move--up", run: () => move(row._key, -1) });
    v.down = SW.iconBtn("chevron", "", { cls: "storage__move storage__move--down", run: () => move(row._key, 1) });
    v.more = SW.iconBtn("more", "", {});
    SW.menu(v.more, () => {
      const r = rowOf(row._key);
      const top = [...(r.overflow && !r.default_overflow && r.type === "bulk" ? [{ label: SW.t("storage_make_default_overflow"), run: () => mark(r, "default_overflow") }] : []),
        ...(r.type === "bulk" && !r.sealed ? [{ label: SW.t("storage_sealed_here"), run: () => mark(r, "sealed") }] : [])];
      if (r.id) top.push({ label: SW.t("adv_storage_label"), run: () => window.open("/setup/api/labels?storage=" + encodeURIComponent(r.id), "_blank", "noopener") });
      return [...top, ...(top.length ? [{ separator: true }] : []), { label: SW.t("common_remove"), danger: true, run: () => remove(r, v.more) }];
    }, { get label() { return SW.t("common_actions_for", { name: rowOf(row._key).name }); } });
    v.el = h("div", { class: "coll__item", role: "rowgroup", "data-id": row._key },
      h("div", { class: "coll__row", role: "row" },
        h("div", { class: "coll__cell", role: "cell", "data-col": "title", "data-prio": 1 }, h("span", { class: "storage__head" }, v.pos, v.name), v.type, v.clash, v.badges, v.errors),
        cell("full", "settings_storage_col_full", v.full), cell("takes", "settings_storage_col_takes", v.takes),
        h("div", { class: "coll__cell", role: "cell", "data-col": "actions" }, h("div", { class: "actions" }, v.edit, v.up, v.down, v.more))));
    items.set(row._key, v);
    return v;
  };
  const paintRow = (row, i) => {
    const v = items.get(row._key) || build(row);
    v.pos.textContent = String(i + 1); v.name.textContent = row.name || "";
    v.type.textContent = SW.t(row.type === "containers" ? "storage_type_containers" : "storage_type_bulk");
    const clash = row.type !== "containers" && (panelData.notices || []).find((n) => n.code === "container_name_clash" && n.location === row.name);
    v.clash.replaceChildren(...(clash ? [SW.status("needs_look", { small: true, text: SW.t("storage_warn_container_name", { set: clash.set }) })] : []));
    v.badges.replaceChildren(...[row.overflow ? "storage_badge_overflow" : null, row.default_overflow ? "storage_badge_default_overflow" : null,
      row.sealed ? "storage_badge_sealed" : null].filter(Boolean).map((k) => SW.status("note", { small: true, text: SW.t(k) })));
    v.full.textContent = panelData.counts_refusal ? SW.t("status_failed") : stFull(row);
    if (panelData.counts_refusal) v.full.title = inventoryReview(panelData.counts_refusal.inventory_reason)?.message ?? panelData.counts_refusal.message;
    else if (row.used === null) v.full.title = SW.t("common_spoolman_unreachable"); else v.full.removeAttribute("title");
    v.takes.textContent = stTakesText(row);
    v.edit.setAttribute("aria-label", SW.t("settings_storage_edit_name", { name: row.name }));
    stRelabel(v.up, SW.t("storage_move_up", { name: row.name })); stRelabel(v.down, SW.t("storage_move_down", { name: row.name }));
    stRelabel(v.more, SW.t("common_more_actions_for", { name: row.name }));
    v.up.setAttribute("aria-disabled", String(i === 0)); v.down.setAttribute("aria-disabled", String(i === rows.length - 1));
    v.el.dataset.position = String(i + 1);
  };
  const place = (el1) => { const tail = table.querySelector(':scope > .coll__item[data-id="new"]'); if (tail) table.insertBefore(el1, tail); else table.append(el1); };
  const paint = () => {
    for (const [key, v] of items) if (!rows.some((r) => r._key === key)) { v.el.remove(); items.delete(key); }
    rows.forEach((r, i) => { paintRow(r, i); const el1 = items.get(r._key).el; if (el1.parentNode !== table) place(el1); });
    const want = rows.map((r) => items.get(r._key).el), have = [...table.children].filter((c) => c.classList.contains("coll__item") && items.has(c.dataset.id));
    if (want.some((w, i) => w !== have[i])) for (const w of want) place(w);
    paintPanelNodes(panel, notices, panelData);
  };
  const cancelPreview = () => { clearTimeout(timer); ++previewing; };
  const preview = () => {
    cancelPreview();
    const n = previewing, started = view;
    const current = () => n === previewing && started === view && el === document.getElementById("set-storage");
    timer = setTimeout(async () => {
      if (!current()) return;
      try {
        const r = await previewStorage(stPayload(rows));
        if (!current()) return;
        panelData = { ...r, counts_refusal: panelData.counts_refusal, rename_unfinished: panelData.rename_unfinished };
        paintPanelNodes(panel, notices, panelData);
        for (const problem of r.errors || []) {
          if (problem.field !== "count" || !problem.id) continue;
          const row = rows.find(x => x.id === problem.id);
          const item = row && items.get(row._key);
          if (!item) continue;
          const message = [SW.t("storage_field_count"), problem.error, problem.fix].filter(Boolean).join(" ");
          item.errors.append(h("span", { class: "field__error", "data-preview-count": "", textContent: message }));
        }
      } catch (e) {
        if (!current()) return;
        const review = e.status === 409 && inventoryReview(e.data?.inventory_reason);
        const reason = review ? refusalText(review) : hubText(e.message);
        const b = SW.banner({ kind: "warn", inline: true, text: SW.t("storage_preview_failed", { reason }) });
        b.dataset.notice = "preview_failed";
        notices.append(b);
      }
    }, 120);
  };
  const commit = () => { for (const v of items.values()) v.errors.replaceChildren(); paint(); input.value = JSON.stringify(stPayload(rows)); preview(); input.dispatchEvent(new Event("change", { bubbles: true })); };
  const move = (key, by) => {
    const i = rows.findIndex((r) => r._key === key), j = i + by;
    if (j < 0 || j >= rows.length) return;
    const a = items.get(rows[i]._key).el, b = items.get(rows[j]._key).el;
    [rows[i], rows[j]] = [rows[j], rows[i]];
    if (by < 0) a.after(b); else b.after(a);
    commit(); SW.announce(SW.t("settings_storage_moved", { name: rows[j].name, position: j + 1, total: rows.length }));
  };
  const mark = (row, flag) => { for (const r of rows) r[flag] = r === row; if (flag === "default_overflow") row.overflow = true; commit(); SW.announce(row.name + ": " + SW.t(flag === "sealed" ? "storage_badge_sealed" : "storage_badge_default_overflow")); };
  async function remove(row, opener) {
    const refusal = row.default_overflow ? SW.t("storage_error_remove_default_overflow") : row.sealed ? SW.t("storage_error_remove_sealed") : null, n = row.used;
    const openDlg = document.querySelector(`#storage-detail-${CSS.escape(row._key)}`);
    if (openDlg && !(await SW.closeDetail(openDlg, { focus: false }))) return;
    const body = n === null || n === undefined ? SW.t("storage_remove_body_unknown") : n ? SW.t("storage_remove_body", { count: n }) : SW.t("storage_remove_body_none");
    const ok = await SW.ask({ kind: "destructive", title: SW.t("storage_remove_title", { name: row.name }), opener, text: body, confirm: SW.t("common_remove"),
      run: refusal ? async (_, { result }) => { SW.result(result, "bad", refusal); return false; } : undefined });
    if (!ok) return;
    const i = rows.indexOf(row); rows = rows.filter((r) => r !== row); commit();
    const next = rows[Math.min(i, rows.length - 1)], v = next && items.get(next._key);
    (v ? v.edit : add).focus();
  }
  function openEditor(row, opener) {
    const isNew = !row, key = isNew ? "new" : row._key, id = "storage-detail-" + key, was = document.getElementById(id);
    if (was) { SW.openDetail(was, { opener }); return; }
    const cur = row ? { ...row, materials: row.materials.slice() } : { type: "bulk", name: "", limit: null, count: null, fill: "none", materials: [], overflow: false };
    const { f, hint, anyHint, result, form, region } = buildEditorForm(cur, isNew, key, id, !isNew && (row.used || 0) > 0);
    const drow = h("div", { class: "coll__row coll__row--detail", role: "row", hidden: true }, h("div", { class: "coll__cell", role: "cell", "aria-colspan": 4 }, region));
    const host = isNew ? h("div", { class: "coll__item", role: "rowgroup", "data-id": "new" }) : items.get(key).el;
    host.append(drow); if (isNew) table.append(host);
    const { val, typeNow, fillNow, materialsNow, check } = makeEditorChecks(form, cur, () => rows.filter((r) => r !== row));
    const advice = row && items.get(key).errors.querySelector("[data-preview-count]");
    if (advice) SW.fieldError(f.count, advice.textContent);
    form.addEventListener("input", cancelPreview);
    form.addEventListener("change", cancelPreview);
    const pick0 = (value) => form.querySelector(`input[name="fill"][value="${value}"]`);
    const sync = () => {
      const containers = typeNow() === "containers", anyOff = !containers && val("overflow").checked;
      f.limit.hidden = containers; f.count.hidden = !containers; f.materials.hidden = fillNow() !== "materials";
      f.overflow.hidden = containers;      // the Hub refuses Individual containers as overflow: the switch is only offered for Bulk storage
      hint.textContent = SW.t(containers ? "storage_type_containers_hint" : "storage_type_bulk_hint");
      pick0("any").disabled = anyOff; anyHint.hidden = !anyOff;
    };
    for (const [name, fn] of Object.entries(check)) {
      const fld = f[name], run = () => SW.fieldError(fld, fn());
      for (const c of form.querySelectorAll(`[name="${name}"]`)) { c.addEventListener("change", run); c.addEventListener("input", () => { if (fld.dataset.state === "error") run(); }); }
    }
    val("overflow").addEventListener("change", () => { if (val("overflow").checked && fillNow() === "any") pick0("none").checked = true; });
    form.addEventListener("change", sync);
    if (cur.overflow && cur.fill === "any") cur.fill = "none";
    sync();
    const g = SW.formGroup(form, { title: isNew ? SW.t("storage_add_location") : cur.name, send: async () => ({}) });
    for (const x of [form.querySelector('[data-action="undo-changes"]')]) if (x) x.remove();
    g.save = async () => {
      const bad = Object.keys(check).filter((name) => { const text = check[name](); SW.fieldError(f[name], text); return !!text; });
      if (!bad.length && cur.type !== typeNow() && typeNow() === "containers" && (cur.default_overflow || cur.sealed)) {
        SW.result(result, "bad", SW.t(cur.default_overflow ? "storage_error_remove_default_overflow" : "storage_error_remove_sealed")); return;
      }
      if (bad.length) { f[bad[0]]._control.focus(); return; }
      const next = { ...cur, name: val("name").value.trim(), type: typeNow(), fill: fillNow(), materials: fillNow() === "materials" ? materialsNow() : [],
        overflow: typeNow() === "bulk" && val("overflow").checked, limit: typeNow() === "bulk" && val("limit").value.trim() ? +val("limit").value : null, count: typeNow() === "containers" ? +val("count").value : null };
      if (!next.overflow) next.default_overflow = false;
      let target = row;
      if (isNew) { target = Object.assign(next, { _key: "n" + (++newKeys), id: undefined, used: 0, free: null }); rows.push(target); } else Object.assign(row, next);
      g.reset(); commit(); await SW.closeDetail(region, { focus: false }); items.get(target._key).edit.focus();
    };
    form.addEventListener("submit", (e) => e.stopPropagation()); form.addEventListener("sw:dirty", (e) => e.stopPropagation());
    region.addEventListener("sw:detail-close", () => {
      drow.remove(); if (isNew) host.remove();
      el.dispatchEvent(new CustomEvent("sw:dirty", { bubbles: true }));
      if (!isNew && items.get(key)) items.get(key).edit.removeAttribute("aria-controls");
      if (isNew) add.removeAttribute("aria-controls");
    });
    (isNew ? add : items.get(key).edit).setAttribute("aria-controls", id);
    SW.openDetail(region, { opener });
    return { form, f };
  }
  // The form stays, with any draft. Its baseline is too old for another save, so only a reload leads on.
  // `saved`: what is saved, or nothing when the footer says it.
  function keepOldList(saved, key, vars) {
    tooOld = SW.t("storage_old_list_refused");
    showBehind([saved, SW.t(key, vars)].filter(Boolean).join(" "));
  }
  function showBehind(message) {
    behind.replaceChildren(SW.banner({ kind: "warn", inline: true, late: true, text: message }));
    behind.hidden = reload.hidden = false;
  }
  // The form snapshots its controls at construction. Mount the canonical rows and their
  // Undo snapshot together, including IDs assigned to newly saved locations.
  function adopt(fresh, expected, saved) {
    if (!el.isConnected) return;
    if (input.value !== expected || el.querySelector(".storage__form")) {
      // Never pair the draft with the fresh list: it was not made from it.
      keepOldList(saved, "storage_list_old");
      return;
    }
    cancelPreview();
    const next = storageGroup({ st: fresh });
    const focused = el.contains(document.activeElement);
    el.replaceWith(next);
    next.dispatchEvent(new CustomEvent("sw:dirty", { bubbles: true, detail: false }));
    if (focused) next.querySelector(".group__title").focus({ preventScroll: true });
    return next;
  }
  let refresh, receipt, unsure;
  async function send(_key, value) {
    cancelPreview();
    const submitted = view;
    refresh = receipt = unsure = null;
    if (tooOld) throw Object.assign(new Error(tooOld), { text: () => tooOld });
    let reply;
    const waiting = (on) => SW.result(el.querySelector(":scope > .group__foot .result"), on ? "run" : null, SW.t("storage_job_waiting"));
    try { reply = await saveStorage(JSON.parse(value), baseline, waiting); } catch (e) {
      if (e.locked) throw e;
      if (e.unknown) {
        tooOld = SW.t("storage_result_unknown");
        reload.hidden = false;
        if (!e.refused) unsure = e.message;
      }
      if (e.jobFailed) reload.hidden = false;
      const errs = e.data && e.data.errors;
      if (e.status === 409 && errs?.some(x => x.field === "base_locations")) reload.hidden = false;
      if (errs && errs.length) {
        for (const v of items.values()) v.errors.replaceChildren();
        for (const x of errs) { const r = x.row == null ? null : rows[x.row], v = r && items.get(r._key); if (v) v.errors.append(SW.status("failed", { small: true, text: x.error })); }
        const first = errs.find((x) => x.row != null) || errs[0], fieldRow = first.row == null ? null : rows[first.row];
        if (fieldRow && ["name", "limit", "count", "materials"].includes(first.field)) setTimeout(() => {
          const open = document.querySelector(".storage__form") ? null : openEditor(fieldRow, items.get(fieldRow._key).edit);
          if (open) SW.fieldError(open.f[first.field], first.error);
        }, 100);
      }
      e.text = () => hubText(e.message);
      throw e;
    }
    // The shared form finishes on the old footer. Acknowledge the actual
    // replacement now, even if the subsequent read cannot refresh counts.
    // Keep committed IDs and the baseline even after a lock or navigation invalidates the receipt.
    settledValue = value;
    const message = [SW.t("settings_storage_saved"), reply.text].filter(Boolean).join(" ");
    // Beside a newer draft the footer's "saved" would read as if it were about that draft: there the banner says it.
    if (submitted === view && input.value === value) receipt = message;
    const inBanner = receipt ? null : SW.t("storage_last_saved");
    if (reply.unread) {
      keepOldList(inBanner, "storage_list_unread", { reason: reply.unread });
      return reply;
    }
    const next = adopt(reply, value, inBanner);
    if (next && submitted === view) {
      SW.result(next.querySelector(".group__foot .result"), "ok", message);
      const current = () => submitted === view && next === document.getElementById("set-storage")
        && next.dataset.state !== "dirty" && !next.querySelector(".storage__form");
      refresh = () => {
        if (current()) callLoadGroup("storage", { quiet: true, fresh: true, current, result: ["ok", message] });
      };
    }
    return reply;
  }
  // The Hub finishes a recorded rename with the next save, also of the same list: the notice asks for just that.
  const resend = () => (panelData.rename_unfinished ? ["locations"] : []);
  const g = SW.formGroup(el, { title: SW.t("settings_group_storage"), send, resend, onSaved(saved) {
    if (!saved.length) {
      // The shared form has just called it a failure, which nobody knows.
      if (unsure) SW.result(el.querySelector(":scope > .group__foot .result"), "warn", unsure);
      return;
    }
    if (refresh) refresh();
    else SW.result(el.querySelector(":scope > .group__foot .result"), receipt ? "ok" : null, receipt);
  } }), undone = g.reset;
  const save = g.save;
  let saving = null;                 // the running save
  g.save = async () => {
    if (saving) return;
    saving = save();
    try { return await saving; } finally { saving = null; }
  };
  input.addEventListener("change", () => {
    const result = el.querySelector(':scope > .group__foot .result[data-state="ok"]');
    if (result) SW.result(result, null);
  });
  g.reset = () => {
    cancelPreview();
    undone();
    rows = (JSON.parse(input.value) || []).map((p) => {
      const was = st.locations.find((l) => l.id === p.id);
      return was ? { ...was, ...p, materials: p.materials.slice(), _key: was.id } : { ...p, materials: p.materials.slice(), used: 0, free: null, _key: "n" + (++newKeys) };
    });
    for (const r of document.querySelectorAll(".storage__detail")) SW.closeDetail(r, { focus: false });
    for (const v of items.values()) v.el.remove();
    items.clear(); panelData = st; paint();
  };
  rows.forEach((r) => build(r)); paint();
  return el;
}
