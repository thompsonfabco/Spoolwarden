import { displayMass } from "./setup_display_units.js";
// Spool detail view, dry-run change helper, home sheet, and facts.
import { api, needCode, theCode, hubText } from "./setup_core.js";
import { hubHasHistory } from "./setup_history.js";

const SW = globalThis.SW;
const spX = (...args) => SW.h(...args);
const spE = (tag, cls, ...kids) => {
  const props = kids[0] && kids[0].constructor === Object ? kids.shift() : {};
  return spX(tag, { class: cls, ...props }, ...kids);
};
const tx = (key, vars) => SW.t(key, vars);
const slotBox = () => spE("p", "result result--block", { role: "status" });

export const spName = (v) => [v.vendor, v.name].filter(Boolean).join(" ") || tx("spools_unnamed");
// the name a control of one spool carries for a screen reader: two spools of one name and colour are told apart by their number
export const spLabel = (v) => `${spName(v)} (${tx("spool_title", { id: v.id })})`;
const SP_WHO = { page: "activity_who_page", cli: "activity_who_cli", hub: "activity_who_hub", device: "activity_who_device", connector: "activity_who_connector" };
const spWho = (actor) => (actor && actor.name) || SW.t(SP_WHO[actor && actor.type] || "activity_who_unknown");
const num = (n) => (typeof n === "number" && Number.isFinite(n) ? n : null);
export const grams = (n) => (num(n) == null ? null : Math.round(n * 10) / 10);
const pad2 = (n) => String(n).padStart(2, "0");
export const when = (iso) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? String(iso || "") : `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
};
export const spHomeText = (v) => (v.home ? tx("spools_home", { home: v.home }) : tx("spools_home_none"));
export const spPrintAt = (ids) => globalThis.open(`/setup/api/labels?${new URLSearchParams({ ids: ids.join(","), size: "62x29" })}`, "_blank", "noopener");

export async function spHomeSheet(view, opener) {
  let rows = [], loadFailed = false;
  try { rows = ((await api("settings/storage")).locations || []); } catch { loadFailed = true; }
  if (loadFailed && view.v.home && !rows.some((l) => l.name === view.v.home)) rows = [{ name: view.v.home, used: null }];
  const label = (l) => {
    if (l.used == null) return l.name + ": " + SW.t("common_unknown");
    const cap = l.limit != null ? l.limit : l.count;
    return cap != null ? tx("spools_home_option_of", { name: l.name, used: l.used ?? 0, capacity: cap }) : tx("spools_home_option", { name: l.name, used: l.used ?? 0 });
  };
  const field = SW.field({ type: "select", label: tx("spools_home_place"), name: "home", options: rows.map((l) => ({ value: l.name, label: label(l) })) });
  if (view.v.home && rows.some((l) => l.name === view.v.home)) field._control.value = view.v.home;
  const out = slotBox();
  if (loadFailed && !rows.length) SW.result(out, "bad", SW.t("common_hub_no_answer"));
  const save = SW.btn(tx("spools_home_save"), { cls: "btn--primary", name: `${tx("spools_home_save")}: ${spLabel(view.v)}` });
  if (!rows.length) SW.disable(save, SW.t("common_hub_no_answer"));
  const cancel = SW.btn(tx("common_cancel"), { cls: "btn--ghost", run: () => dlg.close() });
  const dlg = SW.sheet({ title: tx("spools_home_title"), body: spE("div", "spools-homesheet", field, out), foot: [cancel, save] });
  save.addEventListener("click", () => needCode(async () => {
    if (!field._control.value) return;
    SW.busy(save, tx("common_working"));
    SW.result(out, "run", tx("common_working"));
    try {
      const r = await api(`spools/${view.v.id}`, { home: field._control.value, dry_run: false, code: theCode() });
      view.update(r.spool); view.events(true);
      const msg = tx("spools_home_done", { location: r.spool.home || field._control.value });
      dlg.close(); SW.toast(msg, "ok");
    } catch (e) {
      if (e.locked) { SW.result(out, null); throw e; }
      SW.result(out, "bad", hubText(e.message));
    } finally { SW.idle(save); }
  }));
  SW.openModal(dlg, opener);
}

function spKv(rows) {
  return spX("dl", { class: "kv" }, rows.map(([k, value, o = {}]) => spE("div", "kv__row", spE("dt", "kv__key", k),
    spE("dd", "kv__value", value == null ? spE("span", "muted", tx("common_empty")) : spE("span", o.mono ? "mono" : null, value)))));
}

function factsOf(v, use) {
  const left = grams(v.remaining_g), net = grams(v.net_g);
  return spKv([
    [tx("spools_col_number"), `#${v.id}`, { mono: true }], [tx("common_field_brand"), v.vendor], [tx("common_field_name"), v.name], [tx("common_field_material"), v.material],
    [tx("common_field_colour"), v.color_hex ? "#" + v.color_hex : null, { mono: true }],
    [tx("spools_fact_left"), left == null ? tx("spools_not_weighed") : net ? `${displayMass(left, g => tx("common_grams", { grams: g }))} / ${displayMass(net, g => tx("common_grams", { grams: g }))}` : displayMass(left, g => tx("common_grams", { grams: g })), { mono: true }],
    [tx("spools_fact_state"), [tx(v.state === "sealed" ? "common_sealed" : v.state === "opened" ? "spool_state_opened" : "common_empty"), v.low ? ", " + tx("spools_low") : ""].join("")],
    [tx("common_field_location"), v.location], [tx("spool_field_tag"), v.tag, { mono: true }], [tx("common_field_lot"), v.lot],
    [tx("spools_fact_last_use"), use === undefined ? "…" : use ? tx("spools_last_use", { grams: grams(use.grams) ?? "?", printer: use.printer, at: when(use.at) }) : tx("spools_last_use_none")]]);
}

function spChange(view, out, o, spToast) {
  const send = (dry, payload) => api(`spools/${view.v.id}${o.path || ""}`, { ...payload, dry_run: dry, code: theCode() });
  const fail = (e) => { if (e.locked) { SW.result(out, null); throw e; } out._said = null; SW.result(out, "bad", hubText(e.message)); };
  const apply = async (payload) => {
    if (o.ask && !(await SW.ask(o.ask(view.v)))) return;
    await needCode(async () => {
      SW.result(out, "run", tx("common_working"));
      let r;
      try { r = await send(false, payload); } catch (e) { fail(e); return; }
      view.update(r.spool);
      if (o.after) o.after(r);
      SW.result(out, "ok", o.done(r));
      view.events(true);
      if (o.toast) spToast(o.toast(r), r, view);
    });
  };
  return async () => {
    const payload = o.body();
    await needCode(async () => {
      SW.result(out, "run", tx("spools_previewing"));
      let r;
      try { r = await send(true, payload); } catch (e) { fail(e); return; }
      const text = o.say(r);
      if (!text) SW.result(out, "neutral", tx("spools_nothing"));
      else {
        SW.result(out, "info", text, { action: { label: o.applyLabel || tx("spools_apply"), name: tx("spools_apply_name", { what: o.applyLabel || o.label }), run: () => apply(payload) } });
        const dismiss = SW.iconBtn("close", tx("common_cancel"), { cls: "result__dismiss", run: () => SW.result(out, null) });
        setTimeout(() => { if (out.dataset.state === "info") out.append(dismiss); }, 35);
      }
    });
  };
}

function buildDetailActions(v0, view, spPlaces, spToast) {
  const weightBox = slotBox(), weight = SW.field({ type: "number", decimal: true, label: tx("common_field_weight_with_spool"), name: "gross", unit: "g", short: true, mono: true,
    hint: tx("spools_weight_hint"), check: (s) => { const n = Number(String(s).replace(",", ".")); return String(s).trim() && Number.isFinite(n) && n > 0 ? null : tx("spools_weight_error"); } });
  const weightGo = SW.btn(tx("spool_update_weight"), { cls: "btn--primary", name: `${tx("spool_update_weight")}: ${spLabel(v0)}` });
  weight._control.addEventListener("input", () => SW.result(weightBox, null));
  weightGo.addEventListener("click", () => {
    const bad = weight._check(); SW.fieldError(weight, bad);
    if (bad) { weight._control.focus(); return; }
    spChange(view, weightBox, { label: tx("spool_update_weight"), body: () => ({ gross: Number(weight._control.value.replace(",", ".")) }),
      say: (r) => (r.spool.remaining_g === r.before.remaining_g ? null : tx("spools_preview_weight", { left: grams(r.before.remaining_g) ?? "?", after: grams(r.spool.remaining_g) })),
      done: (r) => tx("spools_done_weight", { grams: grams(r.spool.remaining_g) }),
      toast: (r) => tx("spools_toast_weight", { name: spName(r.spool), id: r.spool.id, grams: grams(r.spool.remaining_g) }) }, spToast)();
  });
  const moveBox = slotBox(), move = SW.field({ type: "select", label: tx("spool_move_title"), name: "location", options: [{ value: "", label: tx("storage_automatic") }] });
  spPlaces().then((names) => { for (const n of names) move._control.append(spX("option", { value: n, text: n })); if (v0.location && names.includes(v0.location)) move._control.value = v0.location; },
    (e) => { if (!(e && e.locked)) SW.result(moveBox, "bad", tx("spool_places_unread", { reason: hubText(e && e.message) }).trim()); });
  const moveGo = SW.btn(tx("spool_move"), { cls: "btn--primary", name: `${tx("spool_move")}: ${spLabel(v0)}` });
  move._control.addEventListener("change", () => SW.result(moveBox, null));
  moveGo.addEventListener("click", spChange(view, moveBox, { label: tx("spool_move"), body: () => (move._control.value ? { location: move._control.value } : { auto_location: true }),
    say: (r) => (r.spool.location === r.before.location ? null : tx(r.placed_text ? "spools_preview_move_why" : "spools_preview_move", { before: r.before.location || tx("spools_no_place"), after: r.spool.location, why: r.placed_text })),
    done: (r) => tx("spool_result_moved", { location: r.spool.location }),
    toast: (r) => tx("spools_toast_move", { name: spName(r.spool), id: r.spool.id, location: r.spool.location || tx("spools_no_place") }) }, spToast));
  const linkBox = slotBox(), linkGo = SW.btn(tx("spools_link_last"), { name: `${tx("spools_link_last")}: ${spLabel(v0)}` });
  let tapped = null;
  linkGo.addEventListener("click", async () => {
    let last;
    try { last = await api("spools/last-tag"); } catch (e) { SW.result(linkBox, "bad", hubText(e.message)); return; }
    if (!last.tag) { SW.result(linkBox, "warn", tx("spool_sheet_no_tag")); return; }
    tapped = last.tag;
    spChange(view, linkBox, { label: tx("spools_link_last"), path: "/link", body: () => ({ tag: tapped.uid }),
      say: (r) => (r.spool.tag === r.before.tag ? null : [tx("spools_preview_link", { tag: r.spool.tag }), r.before.state === "sealed" && r.spool.state === "opened" ? " " + tx("spools_preview_link_opens") : ""].join("")),
      done: () => tx("spool_result_tag_linked"),
      toast: (r) => tx("spools_toast_link", { tag: r.spool.tag, name: spName(r.spool), id: r.spool.id }) }, spToast)();
  });
  const emptyBox = slotBox(), emptyGo = SW.btn(tx("spool_mark_empty"), { cls: "btn--danger", name: `${tx("spool_mark_empty")}: ${spLabel(v0)}` });
  emptyGo.addEventListener("click", spChange(view, emptyBox, { label: tx("spool_mark_empty"), applyLabel: tx("spool_mark_empty"), body: () => ({ empty: true }),
    say: (r) => (r.before.state === "empty" ? null : tx("spools_preview_empty", { left: grams(r.before.remaining_g) ?? 0 })),
    ask: (v) => ({ kind: "destructive", title: tx("spools_ask_empty_title", { id: v.id }), text: tx("spools_ask_empty_text", { name: spName(v) }), confirm: tx("spool_mark_empty") }),
    done: () => tx("spools_done_empty"),
    toast: (r) => tx("spools_toast_empty", { name: spName(r.spool), id: r.spool.id }) }, spToast));
  const printGo = SW.btn(tx("spools_print_label"), { cls: "spools-print-one", name: tx("spools_print_label_name", { name: spLabel(v0) }) });
  printGo.addEventListener("click", () => spPrintAt([view.v.id]));
  return { weight, weightGo, weightBox, move, moveGo, moveBox, linkGo, linkBox, emptyGo, emptyBox, printGo };
}

function passportPanel(view, record) {
  const locator = spX("p", {}), timeline = spX("div", { "aria-live": "polite" });
  const panel = spX("details", {}, spX("summary", {}, tx("passport_title")), locator);
  let generation = 0;
  function locatorText(loc) {
    return tx("passport_last_known", { location: loc.location || tx("common_unknown"),
      at: loc.at ? when(loc.at) : tx("common_unknown") });
  }
  const print = SW.btn(tx("passport_print"), { run: () => {
    const win = window.open("", "_blank");
    if (!win) { SW.toast(tx("passport_print_blocked"), "warn"); return; }
    win.opener = null;
    win.document.title = tx("passport_locator");
    const title = win.document.createElement("h1"), place = win.document.createElement("p");
    title.textContent = "#" + view.v.id + " " + spName(view.v);
    place.textContent = locator.textContent;
    win.document.body.append(title, place);
    win.focus(); win.print();
  } });
  panel.append(print, timeline);
  panel.addEventListener("toggle", async () => {
    const mine = ++generation;
    if (!panel.open) return;
    locator.textContent = locatorText({ location: view.v.location, at: view.v.checked_out_since });
    timeline.replaceChildren();
    try {
      const base = await record();
      if (mine !== generation) return;
      locator.textContent = locatorText(base.locator);
      const data = await api(`spools/${view.v.id}/passport?authority=${encodeURIComponent(base.authority)}`);
      if (mine !== generation) return;
      locator.textContent = locatorText(data.locator);
      const list = spX("ol", {});
      for (const ev of data.events) {
        const about = [ev.title, ev.text, ev.actor, ev.source, ev.undone ? tx("spools_event_undone") : "",
          ev.mass_delta_g == null ? "" : tx("passport_delta", { grams: ev.mass_delta_g })].filter(Boolean);
        const ref = ev.link ? spX("a", { href: ev.link }, when(ev.at)) : spX("time", { dateTime: ev.at }, when(ev.at));
        list.append(spX("li", {}, ref, " · " + about.join(" · ")));
      }
      timeline.replaceChildren(spX("p", {}, tx(data.coverage === "complete" ? "passport_coverage_complete" : "passport_coverage", {
        earliest: data.earliest ? when(data.earliest) : tx("common_unknown")
      })), ...(data.unbound_history ? [spX("p", {}, tx("passport_unbound"))] : []), list);
    } catch (e) {
      if (mine === generation) timeline.replaceChildren(spX("p", {}, hubText(e.message)));
    }
  });
  return panel;
}

export function spoolDetail(v0, view, id, { spPlaces, spToast, spCanCO, spReturn, wanted, spaddressOf }) {
  let use;
  const facts = spE("div", "spools-facts");
  const paintFacts = (v) => facts.replaceChildren(factsOf(v, use));
  const back = SW.iconBtn("chevron", tx("detail_back", { name: tx("nav_spools") }), { cls: "detail__back" });
  const closeBtn = SW.iconBtn("close", tx("detail_close", { name: spLabel(v0) }), { cls: "detail__close" });
  const title = spX("h2", { class: "detail__title", id: id + "-title", tabindex: "-1", text: spName(v0) });
  const act = buildDetailActions(v0, view, spPlaces, spToast);
  const eventsBox = spE("div", "spools-events");
  let asked = false;
  view.events = async (again) => {
    if (!hubHasHistory("activity") || (asked && !again)) return;
    asked = true;
    let r;
    try { r = await api(`activity?subject=${encodeURIComponent("spool:" + v0.id)}&newest=10`); } catch { eventsBox.replaceChildren(spE("p", "muted", tx("spools_events_error"))); return; }
    const list = (r.events || []).slice(-10).reverse();
    eventsBox.replaceChildren(list.length ? spKv(list.map((ev) => [when(ev.at), [ev.text || ev.title || "", " · " + spWho(ev.actor), ev.undone ? ` (${tx("spools_event_undone")})` : ""].join("")]))
      : spE("p", "muted", tx("spools_events_none")));
  };
  const homeLine = spE("p", "spools-homeline", { hidden: true });
  const paintHome = (v) => {
    const on = spCanCO() && v.checked_out === true;
    homeLine.hidden = !on;
    if (!on) { homeLine.replaceChildren(); return; }
    const what = v.home ? tx("spools_return_to", { home: v.home }) : tx("spools_return");
    homeLine.replaceChildren(spE("span", "spools-homeline__text", spHomeText(v)), " ",
      SW.btn(tx("spools_change_home"), { cls: "btn--ghost", name: tx("spools_change_home_name", { name: spLabel(v) }), run: (e) => spHomeSheet(view, e.currentTarget) }), " ",
      SW.btn(what, { cls: "btn--ghost", name: tx("spools_return_name", { what, name: spLabel(v) }), run: (e) => spReturn(v.id, e.currentTarget) }));
  };
  const syncEmpty = (v) => {
    const isEmpty = v.state === "empty";
    SW.disable(act.weightGo, isEmpty ? tx("common_empty") : null);
    SW.disable(act.linkGo, isEmpty ? tx("common_empty") : null);
    SW.disable(act.emptyGo, isEmpty ? tx("common_empty") : null);
  };
  const actions = (field, button, out) => spE("div", "spools-act", spE("div", "spools-act__row", field, button), out);
  view.paintDetail = (nv) => { title.textContent = spName(nv); paintFacts(nv); paintHome(nv); syncEmpty(nv); };
  paintFacts(v0); paintHome(v0); syncEmpty(v0);
  const readRecord = () => api(`spools/${v0.id}`);
  readRecord().then((r) => { use = r.last_use || null; paintFacts(view.v); }, () => { use = null; paintFacts(view.v); });
  const region = spX("section", { class: "detail", id, "aria-labelledby": id + "-title", hidden: true }, spE("header", "detail__head", back, title, closeBtn),
    spE("div", "detail__body",
      spE("div", "detail__section", spE("h3", "detail__heading", tx("spools_fact_state")), facts, homeLine, passportPanel(view, readRecord)),
      hubHasHistory("activity") ? spE("div", "detail__section", spE("h3", "detail__heading", tx("spools_events_title")), eventsBox) : null,
      spE("div", "detail__section", spE("h3", "detail__heading", tx("spools_group_change")),
        actions(act.weight, act.weightGo, act.weightBox), actions(act.move, act.moveGo, act.moveBox),
        spE("div", "spools-act", spE("div", "spools-act__row", act.linkGo), act.linkBox),
        spE("div", "spools-act", spE("div", "spools-act__row", act.printGo)),
        spE("div", "detail__remove", spE("h3", "detail__heading", tx("spools_group_empty")), spE("div", "spools-act", spE("div", "spools-act__row", act.emptyGo), act.emptyBox)))));
  region.addEventListener("sw:detail-close", () => {
    wanted.delete(view.v.id);
    if (location.hash === spaddressOf(view.v.id)) history.replaceState(null, "", spaddressOf());
  });
  return region;
}
