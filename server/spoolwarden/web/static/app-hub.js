// Hub at a glance, undo/activity history, CSV downloads, and Checked-out filter.
import { BASE, HUB_PAGE, SW, act, api, fill, h, needsHub, openHere, resultLine, tt } from "./app-core.js";
import { databaseStatus } from "./shared/datastore-status.js";

let hubCache = null;
Object.defineProperty(globalThis, "hubCache", { get: () => hubCache, set: (v) => { hubCache = v; }, configurable: true });
export async function hubInfo(fresh) {
  if (!HUB_PAGE) return null;
  if (!fresh && hubCache && Date.now() - hubCache.at < 30000) return hubCache.data;
  try { const data = await api("hub"); hubCache = { at: Date.now(), data }; return data; }
  catch (e) { if (e instanceof SW.HubError && e.status === 404) { hubCache = { at: Date.now(), data: null }; return null; } throw e; }
}

export function whenText(v) {
  if (v == null || v === "") return "";
  if (typeof v === "string" && /^\d+(\.\d+)?$/.test(v.trim())) v = Number(v);
  const d = typeof v === "number" ? new Date(v < 1e12 ? v * 1000 : v) : new Date(v);
  return isNaN(d) ? String(v) : d.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
}

export const gettingStartedText = (g) => (g && !g.hidden && !g.finished && g.total > g.done) ? tt("hub_getting_started_line", { done: g.done, total: g.total }) : "";

export function hubSheet(opener, reuse) {
  const body = h("div", { class: "hubglance" }), rest = h("div");
  // the database's state stands by itself: it is told while the rest of the sheet cannot be read
  const database = databaseStatus({ load: () => SW.api("datastore-status"), box: "settings__group", heading: "settings__title" });
  body.append(database, rest);
  const dlg = SW.sheet({ title: tt("hub_screen_title"), body,
    foot: SW.btn(SW.t("status_done"), { cls: "btn--primary", action: "done", run: () => dlg.close() }) });
  openHere(dlg, opener, reuse);
  fill(rest, tt("hub_screen_title"), async () => {
    const d = await hubInfo(true);
    if (!d) return h("p", { class: "muted" }, tt("hub_unavailable"));
    const group = (title, ...kids) => h("section", { class: "settings__group" }, h("h2", { class: "settings__title" }, title), ...kids.filter(Boolean),
      h("p", { class: "muted hubglance__change" }, tt("hub_change_on_page")));
    const list = (rows) => h("ul", { class: "hubglance__list" }, ...rows.map((r) => h("li", {}, r)));
    const checks = (d.checks || []).map((c) => [c.text, c.fix ? " " + c.fix : "", c.state && c.state !== "ok" ? " (" + c.state + ")" : ""].join(""));
    const gs = gettingStartedText(d.getting_started);
    const dev = (x) => [x.name, x.kind, x.version, x.last_seen ? whenText(x.last_seen) : "", x.out_of_date ? tt("hub_out_of_date") : "", x.this ? tt("hub_this_device") : ""].filter(Boolean).join(" · ");
    return [
      group(tt("hub_group_status"), checks.length ? list(checks) : h("p", { class: "muted" }, tt("hub_status_none"))),
      gs ? group(tt("hub_group_getting_started"), h("p", {}, gs)) : null,
      group(tt("hub_group_version"), h("p", {}, tt("hub_version_installed", { version: d.version || "" })),
        d.newest ? h("p", { class: "muted" }, tt("hub_version_newest", { version: d.newest.version || "", when: whenText(d.newest.checked_at) })) : null,
        d.update_available ? h("p", {}, tt("hub_update_available")) : null),
      group(tt("hub_group_features"), list((d.features || []).map((f) => f.name + " · " + tt(f.on ? "hub_on" : "hub_off")))),
      group(tt("hub_group_catalog"), h("p", {}, d.catalog && d.catalog.version ? tt("hub_catalog_version", { version: d.catalog.version, when: whenText(d.catalog.checked_at) }) : tt("hub_catalog_none"))),
      group(tt("hub_group_backups"), h("p", {}, (d.backup && d.backup.last_at ? tt("hub_backup_last", { when: whenText(d.backup.last_at) }) : tt("hub_backup_none")) + " · "
        + tt(d.backup && d.backup.nightly ? "hub_nightly_on" : "hub_nightly_off"))),
      group(tt("hub_group_reader"), h("p", {}, [d.reader && d.reader.engine, tt(d.reader && d.reader.key_set ? "hub_reader_key_set" : "hub_reader_key_missing")].filter(Boolean).join(" · "))),
      group(tt("hub_group_devices"), list((d.devices || []).map(dev))),
      ...historyGroup(),
      d.records_kept != null ? group(tt("hub_group_recent"), h("p", {}, tt("hub_records_kept", { count: d.records_kept }))) : null,
      h("p", { class: "hubglance__links" }, h("a", { class: "btn", href: HUB_PAGE }, SW.t("common_open_hub_page"))),
    ];
  });
}

const undoWhy = (x) => {
  const c = [x?.data?.error, x?.data?.code].find((code) => ["changed_since", "too_old", "already_undone", "not_undoable", "tag_save_pending", "tag_taken"].includes(code));
  return SW.unconfirmedText(x) || tt(c ? "history_undo_" + c : "history_undo_failed");
};

export async function undoEvent(id) {
  try { await api(`events/${encodeURIComponent(id)}/undo`, { body: {} }); SW.toast(tt("history_undo_put_back"), "ok"); return true; }
  catch (x) { SW.toast(undoWhy(x), "bad"); return false; }
}

export async function offerUndo(spoolId, text, done, eventId) {
  let e = eventId != null ? { id: eventId, undo: { possible: true } } : null;
  if (!e) {
    try { e = ((await api(`activity?subject=spool:${spoolId}&newest=1`)).events || []).slice(-1)[0]; } catch (x) { return false; }
  }
  if (!e || !e.undo || !e.undo.possible) return false;
  SW.toast(text, "ok", { action: { label: SW.t("common_undo"), run: async () => { if (await undoEvent(e.id) && done) done(); } } });
  return true;
}

function eventRow(e) {
  const who = e.actor && e.actor.name ? " " + tt("history_by", { who: e.actor.name }) : "";
  return h("li", { class: "history__row" }, h("span", { class: "history__text" }, (e.text || e.title || e.kind || "") + (e.undone ? " " + tt("history_undone") : "")),
    h("span", { class: "history__when muted mono" }, whenText(e.at) + who));
}

export function historyBox(id) {
  const box = h("div", { class: "history" });
  const load = async () => {
    let list;
    try { list = ((await api(`activity?subject=spool:${id}&newest=10`)).events || []).slice().reverse(); } catch (x) { box.replaceChildren(); return false; }
    box.replaceChildren(list.length ? h("ul", { class: "history__list" }, list.map(eventRow)) : h("p", { class: "muted" }, tt("history_none")));
    return true;
  };
  return { box, load };
}

export const downloadLink = (key, label, query) => h("a", { class: "btn btn--ghost", href: `${BASE}/api/export/${key}.csv${query ? "?" + query : ""}`, download: `${key}.csv`, "data-action": "download-" + key }, label);

function healthTable(days, region) {
  return fill(region, tt("health_title"), async () => {
    const r = await api(`health?days=${days}`), rows = r.changes || [];
    const state = (s) => tt("health_state_" + s) || s;
    const since = r.since ? h("p", { class: "muted" }, tt("health_since", { date: whenText(r.since) })) : null;
    return [h("p", { class: "muted" }, tt("health_days", { days })), since,
      rows.length ? h("table", { class: "health__table" }, h("thead", {}, h("tr", {}, ...["time", "check", "from", "to"].map((k) => h("th", { scope: "col" }, tt("health_col_" + k))))),
        h("tbody", {}, rows.map((c) => h("tr", {}, h("td", {}, whenText(c.at)), h("td", {}, c.text || c.key || ""), h("td", {}, state(c.from)), h("td", {}, state(c.to))))))
        : h("p", { class: "muted" }, tt("health_none")),
      days === 7 ? SW.btn(tt("health_30"), { cls: "btn--ghost", action: "health-30", run: () => healthTable(30, region) })
        : SW.btn(tt("health_days", { days: 7 }), { cls: "btn--ghost", action: "health-7", run: () => healthTable(7, region) })];
  });
}

function historyGroup() {
  const region = h("div", { class: "health" });
  const group = (title, ...kids) => h("section", { class: "settings__group" }, h("h2", { class: "settings__title" }, title), ...kids);
  return [group(tt("health_title"), SW.btn(tt("health_show"), { cls: "btn--ghost", action: "health-show", run: (e) => { e.currentTarget.hidden = true; healthTable(7, region); } }), region),
    group(tt("downloads_title"), h("p", { class: "downloads__row" }, downloadLink("spoolman-spools", tt("download_spoolman_spools")), " ", downloadLink("recent", tt("download_recent"))))];
}

globalThis.SW_HISTORY = { offerUndo, undoEvent, downloadLink };
globalThis.SW_LANG = { code: () => document.documentElement.lang || "en" };

export const knowsCheckedOut = (res) => !!res && Array.isArray(res.filters) && res.filters.includes("checked_out");
export const coView = (r) => (r && r.view) || r || {};
export const homeLine = (v) => (v.home ? tt("checked_out_home", { home: v.home }) : tt("checked_out_home_none"));
export const returnLabel = (v) => (v.home ? tt("checked_out_return_to", { home: v.home }) : tt("checked_out_return"));

export function sinceText(v) {
  if (v == null || v === "") return "";
  const n = typeof v === "number" ? v : /^\d+(\.\d+)?$/.test(String(v).trim()) ? Number(v) : null;
  const d = n != null ? new Date(n < 1e12 ? n * 1000 : n) : new Date(v);
  if (isNaN(d)) return "";
  const p = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

export function returnedText(r) {
  const s = r && r.spool, at = s && ((s.view && s.view.location) || s.location);
  const base = at ? tt("checked_out_returned_to", { location: at }) : tt("checked_out_returned");
  return r && r.printer_notified === false ? `${base} ${SW.t("spools_return_printer_not_told")}` : base;
}

export async function returnSpool(id, done) {
  const r = await api(`spools/${encodeURIComponent(id)}/return`, { body: {} });
  const text = returnedText(r);
  offerUndo(id, text, done, r.event_id).then((offered) => { if (!offered) SW.toast(text); });
  return { r, text };
}
globalThis.returnSpool = returnSpool;

export function checkedOutFilter(o) {
  const st = { known: false, on: false, rows: null, total: 0 };
  const chip = h("button", { class: "btn spools__low hidden", type: "button", "aria-pressed": "false", "data-action": "checked-out", on: { click: () => o.toggle(!st.on) } });
  const paint = () => {
    chip.classList.toggle("hidden", !st.known);
    chip.textContent = tt("checked_out_chip", { count: st.total });
    chip.setAttribute("aria-pressed", String(st.on));
  };
  let stamp = 0;
  async function load() {
    const mine = ++stamp;
    try {
      const res = await api("spools?filter=checked_out");
      if (mine !== stamp) return;
      st.known = knowsCheckedOut(res); st.rows = st.known ? (Array.isArray(res.spools) ? res.spools : []) : null;
      st.total = st.known ? (Number.isInteger(res.total) ? res.total : st.rows.length) : 0;
    } catch (e) {
      if (mine !== stamp) return;
      if (!(e instanceof SW.HubError && e.unreachable)) { st.known = false; st.rows = null; }
    }
    const was = st.on;
    if (!st.known) st.on = false;
    paint(); o.known();
    if (st.on) draw(); else if (was) o.toggle(false);
  }
  function row(r) {
    const v = coView(r), id = v.id ?? r.id, line = resultLine(), since = sinceText(v.checked_out_since);
    const at = v.loaded ? tt("checked_out_in", { printer: v.loaded.printer || v.loaded.printer_id || "?", slot: v.loaded.slot || "?" }) : v.location || "?";
    const name = [v.vendor, v.name].filter(Boolean).join(" ") || SW.t("spool_title", { id });
    const colour = /^[0-9A-Fa-f]{6}$/.test(v.color_hex || "") ? "#" + v.color_hex : "";
    const back = needsHub(SW.btn(returnLabel(v), { cls: "spools__return", action: "return-spool", run: (e) => act(line, SW.t("common_working"), async () => { await returnSpool(id, () => load()); load(); return null; }, { button: e.currentTarget }) }));
    return h("li", { class: "spools__co" }, h("button", { class: "spools__row", type: "button", on: { click: (e) => o.open(id, e.currentTarget) } },
      SW.swatch(colour, {}),
      h("span", { class: "spools__row-text" }, h("b", { textContent: name }), h("span", { class: "muted mono", textContent: SW.t("spool_title", { id }) }),
        h("span", { class: "muted", textContent: at }), h("span", { class: "muted", textContent: homeLine(v) }),
        since ? h("span", { class: "muted", textContent: tt("checked_out_since", { time: since }) }) : null),
      SW.icon("chevron", "icon--s spools__chevron")), back, line);
  }
  function draw() {
    if (!st.rows) { o.box.replaceChildren(h("p", { class: "muted", textContent: SW.t("common_working") })); return; }
    o.box.replaceChildren(...[st.rows.length ? h("ul", { class: "spools__rows" }, ...st.rows.map(row)) : h("p", { class: "spools__none", textContent: tt("checked_out_empty") }),
      st.total > st.rows.length ? h("p", { class: "muted", textContent: tt("checked_out_shown", { shown: st.rows.length, count: st.total }) }) : null].filter(Boolean));
  }
  return { chip, st, load, draw, paint };
}
