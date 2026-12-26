// The Devices section: paired devices, Weigh Stations asking to pair, web app, and Tag Readers.
import { h, api, S, theCode, say, card, boxFor, lockNote, hubText } from "./setup_core.js";
import { later, fill } from "./setup_regions.js";
import { change, asking, destroy } from "./setup_form_kit.js";
import { devT, devKindKey, devGroup, devParts, devCodeBlock, devQr, devHead, devActionsHead, devCell, devRow, devTable, devWhenOpen, devRetry, devMeta, setDevMetaEl } from "./setup_devices_ui.js";
import { devPair, devPairHere } from "./setup_devices_pair.js";
import { devDetail, devByAddress, devOod, devSeen, refreshReader } from "./setup_devices_detail.js";

const SW = globalThis.SW;
const ASK_EVERY = 5000;
const devAnswering = new Set();
let devQrUrls = [];
let pageHeadHook = () => {};
let hubWebMenuItemHook = null;

export function registerDevicesHooks({ pageHead, hubWebMenuItem }) {
  if (pageHead) pageHeadHook = pageHead;
  if (hubWebMenuItem) hubWebMenuItemHook = hubWebMenuItem;
}

function devHeader() {
  const phone = SW.btn(SW.t("devices_pair_phone"), { cls: "btn--primary", icon: "plus", action: "pair-phone", run: () => devPair("phone") });
  const sync = SW.btn(SW.t("devices_link_sync"), { action: "link-sync", run: () => devPair("pc") });
  const more = SW.iconBtn("more", SW.t("common_more_actions"), { action: "pair-more" });
  more.dataset.pageMenu = "1";
  const here = S.modules.some((m) => m.name === "station" && m.on);
  SW.menu(more, () => [{ label: SW.t("devices_link_station"), action: "link-station", run: () => devPair("station") },
    { label: devT("devices_link_home_assistant"), action: "link-ha", run: () => devPair("home-assistant") },
    ...(here ? [{ label: SW.t("devices_pair_station_here"), action: "pair-here", run: () => devPairHere() }] : []),
    ...(S?.passphrase?.web && hubWebMenuItemHook ? [{ separator: true }, hubWebMenuItemHook()] : [])],
  { label: SW.t("common_more_actions") });
  const metaEl = h("p", { class: "page-head__meta" });
  setDevMetaEl(metaEl);
  devMeta();
  pageHeadHook(metaEl, h("div", { class: "page-head__actions" }, sync, more, phone));
}

function devKindLine(d) {
  if (!d.kind || d.kind === "builtin") return d.kind === "builtin" && d.version ? devT("devices_version", { version: d.version }) : null;
  return devT("devices_kind_version", { kind: devT("devices_kind_" + devKindKey(d.kind)), version: d.version ? devT("devices_version", { version: d.version }) : devT("devices_version_unknown") });
}

function devMerge(info) {
  const by = new Map((info || []).map((r) => [r.id, r]));
  const own = S.devices.map((d) => { const r = by.get(d.id) || {}; return { ...d, kind: r.kind, version: r.version, newest: r.newest, newest_release: r.newest_release, out_of_date: !!r.out_of_date, advice: r.advice, page: !!r.page, panel: r.panel, panel_notice: r.panel_notice }; });
  return [...own, ...(info || []).filter((r) => r.kind === "reader")];
}

function devRowFor(d) {
  const at = boxFor("device:" + d.id), isReader = d.kind === "reader";
  const unpair = d.built_in || isReader ? null : SW.btn(SW.t("devices_unpair"), { cls: "btn--ghost", name: SW.t("devices_unpair_named", { name: d.name }), action: "unpair",
    run: () => asking(at, `devices/${encodeURIComponent(d.id)}/revoke`, destroy("devices_unpair_title", "devices_unpair_body", "devices_unpair", { name: d.name }),
      undefined, () => say(at, SW.t("devices_unpaired", { name: d.name }), true)) });
  const open = SW.btn(devT("devices_open"), { name: devT("devices_open_named", { name: d.name }), action: "open", run: () => devDetail(d) });
  const kindLine = devKindLine(d), ood = devOod(d);
  const rowEl = devRow(d.id, at, 4,
    devCell("title", 1, null, h("span", { class: "devices__name", textContent: d.name }),
      d.built_in ? [" ", SW.status("note", { text: SW.t("devices_built_in"), small: true }), h("span", { class: "coll__sub muted", textContent: SW.t("devices_built_in_line") })] : null,
      kindLine ? h("span", { class: "coll__sub muted", textContent: kindLine }) : null,
      d.panel ? h("span", { class: "coll__sub muted", textContent: d.panel }) : null,
      ood ? h("span", { class: "coll__sub" }, SW.status("needs_look", { text: ood, small: true })) : null,
      d.panel_notice ? h("span", { class: "coll__sub" }, SW.status("needs_look", { text: d.panel_notice, small: true })) : null),
    devCell("paired", 2, SW.t("devices_col_paired"), d.paired || SW.t("common_unknown")),
    devCell("last_seen", 1, SW.t("devices_col_last_seen"), devSeen(d),
      d.reachable === true ? SW.status("ok", { text: SW.t("devices_reach_ok"), small: true })
        : d.reachable === false ? SW.status("offline", { text: SW.t("devices_reach_down"), small: true }) : null),
    devCell("actions", 1, null, h("div", { class: "actions" }, open, unpair)));
  if (d.page || d.kind === "reader") {
    const mainRow = rowEl.firstElementChild;
    mainRow.style.cursor = "pointer";
    mainRow.addEventListener("click", (e) => { if (!e.target.closest("button, a, input, select")) devDetail(d); });
  }
  return rowEl;
}

function devPairedTable(list) {
  return list.length
    ? devTable("coll--paired", SW.t("devices_paired_title"), [devHead("title", SW.t("devices_col_device")), devHead("paired", SW.t("devices_col_paired"), 2),
      devHead("last_seen", SW.t("devices_col_last_seen"), 1), devActionsHead()], list.map(devRowFor))
    : SW.empty({ icon: "devices", title: SW.t("devices_empty"), level: 3 });
}

export function pairCard() {
  devHeader();
  const box = boxFor("pair"), body = h("div");
  let generation = 0;
  const read = () => {
    const mine = ++generation;
    const L = SW.loading(body, { thing: SW.t("devices_paired_title"), items: 3, onTry: devRetry(() => read()), title: SW.t("devices_paired_title") });
    const finish = () => {
      if (mine !== generation || !body.isConnected) { L.cancel(); return false; }
      L.done();
      return true;
    };
    return api("devices").then((r) => {
      if (!finish()) return;
      const list = devMerge(r.devices);
      fill(body, devPairedTable(list));
      refreshReader?.(list, r.read);
      devByAddress(list);
    },
      (e) => {
        const current = finish();
        if (e.locked) throw e;
        if (!current) return;
        fill(body, SW.errorState({ title: SW.t("devices_paired_error", { reason: "" }).trim(), text: hubText(e.message), level: 3, onTry: devRetry(() => read()) }), devPairedTable(devMerge(null)));
      });
  };
  later(read());
  return card(SW.t("devices_paired_title"), box, body);
}

async function devAnswer(id, run) {
  if (devAnswering.has(id)) return;
  devAnswering.add(id);
  try { await run(); } finally { devAnswering.delete(id); }
}

function stationAskRows(list) {
  return list.length ? list.map((q) => {
    const box = boxFor("request:" + q.id), line = SW.t("devices_request_line", { name: q.name, address: q.address, code: "\u0001" }).split("\u0001");
    return h("div", { class: "item", "data-key": q.id },
      h("p", {}, line[0], h("b", { class: "devices__digits mono", textContent: devGroup(q.code) }), line[1]),
      h("p", { class: "muted", textContent: SW.t("devices_request_hint") }),
      h("div", { class: "row" },
        SW.btn(SW.t("devices_request_pair"), { cls: "btn--primary", name: SW.t("devices_request_pair_named", { name: q.name }), action: "pair",
          run: () => devAnswer(q.id, () => change(box, `stations/requests/${q.id}/pair`, {}, () => say(box, SW.t("devices_request_paired", { name: q.name }), true))) }),
        SW.btn(SW.t("devices_request_refuse"), { name: SW.t("devices_request_refuse_named", { name: q.name }), action: "refuse",
          run: () => devAnswer(q.id, () => change(box, `stations/requests/${q.id}/refuse`, {}, () => say(box, SW.t("devices_request_refused", { name: q.name }), true))) })),
      box);
  }) : [h("p", { class: "muted", textContent: SW.t("devices_requests_none") })];
}

export function stationAsksCard() {
  const body = h("div"), note = h("div", { role: "status" });
  let me = 0, timer = 0, loaded = false, seen = null, L = null;
  const stop = () => { clearInterval(timer); timer = 0; };
  const failed = (e) => SW.errorState({ title: SW.t("devices_requests_error", { reason: "" }).trim(), text: hubText(e.message), level: 3, onTry: devRetry(() => read()) });
  async function read(quiet = false) {
    const n = ++me;
    if (!quiet && !loaded && !L) L = SW.loading(body, { thing: SW.t("devices_requests_title"), items: 1, onTry: devRetry(() => read()), title: SW.t("devices_requests_error", { reason: "" }).trim() });
    let r;
    try { r = await api("stations/requests", { code: theCode() }); } catch (e) {
      if (e.locked) throw e;
      if (n !== me || !body.isConnected) return;
      if (L) { L.done(); L = null; }
      if (!loaded) fill(body, failed(e));
      return;
    }
    if (n !== me || SW.lock.state === "locked" || !body.isConnected) return;
    if (L) { L.done(); L = null; }
    const sig = JSON.stringify(r.requests.map((q) => [q.id, q.name, q.address, q.code]));
    if (loaded && sig === seen) return;
    const a = document.activeElement, at = body.contains(a) && a.closest("[data-key]") ? [a.closest("[data-key]").dataset.key, a.dataset.action] : null;
    loaded = true; seen = sig;
    fill(body, ...stationAskRows(r.requests));
    const back = at && body.querySelector(`[data-key="${CSS.escape(at[0])}"] [data-action="${at[1]}"]`);
    if (back) back.focus({ preventScroll: true });
  }
  devWhenOpen(body, (open) => {
    stop(); me++; loaded = false; seen = null; L = null; body.removeAttribute("aria-busy");
    if (!open) { body.replaceChildren(); note.replaceChildren(lockNote("devices_requests_locked")); return; }
    note.replaceChildren();
    timer = setInterval(() => {
      if (!body.isConnected) { stop(); return; }
      if (!document.hidden && SW.lock.state !== "locked") read(true).catch((e) => { if (e.locked) SW.setLock("locked"); });
    }, ASK_EVERY);
    return read();
  });
  return card(SW.t("devices_requests_title"), note, body);
}

export function webAppCard() {
  const body = h("div"), note = h("div", { role: "status" });
  const el = card(SW.t("devices_webapp_title"), body, note);
  let me = 0, loaded = false, L = null;
  const load = (open) => {
    const n = ++me;
    if (!loaded && !L) L = SW.loading(body, { thing: SW.t("devices_webapp_title"), items: 2, onTry: devRetry(() => load(SW.lock.state !== "locked")), title: SW.t("devices_webapp_error", { reason: "" }).trim() });
    return (open ? api("webapp", { code: theCode() }) : api("webapp")).then((r) => {
      if (n !== me) return;
      if (L) { L.done(); L = null; }
      loaded = true;
      note.replaceChildren(...(r.public_hidden ? [lockNote("lock_hidden_note")] : []));
      devQrUrls.forEach((u) => URL.revokeObjectURL(u));
      devQrUrls = [];
      fill(body, h("p", { textContent: SW.t("devices_webapp_home") }),
        h("div", { class: "devices__web" }, devCodeBlock(SW.t("devices_webapp_home_caption"), r.url),
          h("a", { class: "btn btn--ghost", href: r.url, target: "_blank", rel: "noopener noreferrer", textContent: devT("devices_open"), "aria-label": devT("devices_open_named", { name: SW.t("devices_webapp_home_caption") }) }),
          devQr(r.qr_svg, SW.t("devices_webapp_home_alt"), devQrUrls)),
        h("p", { class: "muted", textContent: SW.t("devices_webapp_hint") }),
        r.public_url ? h("p", { textContent: SW.t("devices_webapp_away") }) : null,
        r.public_url ? h("div", { class: "devices__web" }, devCodeBlock(SW.t("devices_webapp_away_caption"), r.public_url),
          h("a", { class: "btn btn--ghost", href: r.public_url, target: "_blank", rel: "noopener noreferrer", textContent: devT("devices_open"), "aria-label": devT("devices_open_named", { name: SW.t("devices_webapp_away_caption") }) }),
          devQr(r.public_qr_svg, SW.t("devices_webapp_away_alt"), devQrUrls)) : null,
        h("p", { textContent: SW.t("devices_webapp_keep") }));
    }, (e) => {
      if (e.locked) throw e;
      if (n !== me) return;
      if (L) { L.done(); L = null; }
      loaded = false;
      fill(body, SW.errorState({ title: SW.t("devices_webapp_error", { reason: "" }).trim(), text: hubText(e.message), level: 3, onTry: devRetry(() => load(SW.lock.state !== "locked")) }));
    });
  };
  devWhenOpen(body, (open) => { body.removeAttribute("aria-busy"); L = null; loaded = false; return load(open); });
  return el;
}

export function readersCard() {
  devMeta();
  const R = S.readers, box = boxFor("readers");
  let devMaking = false;
  const name = SW.field({ label: SW.t("common_field_name"), name: "name", placeholder: SW.t("devices_readers_name_placeholder"), attrs: { "aria-required": "false" } });
  const make = SW.btn(SW.t("devices_readers_make"), { action: "make-token", run: async () => {
    if (devMaking) return;
    devMaking = true;
    try {
      await change(box, "readers", { name: name._control.value }, (r) => say(box, [
        h("p", { textContent: SW.t("devices_readers_new", { id: r.id, name: r.name }) }), devCodeBlock(SW.t("devices_readers_token"), r.token),
        SW.banner({ kind: "warn", inline: true, text: devParts(SW.t("devices_readers_once")) })], true));
    } finally { devMaking = false; }
  } });
  name._control.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); if (!e.repeat) make.click(); } });
  const rows = R.list.map((t) => {
    const at = boxFor("reader:" + t.id);
    return devRow(t.id, at, 4,
      devCell("title", 1, null, h("span", { class: "devices__name", textContent: t.name })),
      devCell("id", 2, SW.t("devices_readers_col_id"), h("span", { class: "mono", textContent: t.id })),
      devCell("made", 3, SW.t("devices_readers_col_made"), String(t.created || "").replace("T", " ").slice(0, 16)),
      devCell("actions", 1, null, h("div", { class: "actions" }, SW.btn(SW.t("devices_readers_revoke"), { cls: "btn--ghost", name: SW.t("devices_readers_revoke_named", { id: t.id }), action: "revoke-token",
        run: () => asking(at, `readers/${encodeURIComponent(t.id)}/revoke`, destroy("devices_revoke_token_title", "devices_revoke_token_body", "devices_revoke_token_confirm", { id: t.id }),
          undefined, () => say(at, SW.t("devices_token_revoked", { id: t.id }), true)) }))));
  });
  return card(SW.t("devices_readers_title"),
    R.error ? h("p", {}, SW.status("failed", { text: hubText(R.error) })) : null,
    R.list.length ? devTable("coll--readers", SW.t("devices_readers_title"), [devHead("title", SW.t("common_field_name")), devHead("id", SW.t("devices_readers_col_id"), 2),
      devHead("made", SW.t("devices_readers_col_made"), 3), devActionsHead()], rows)
      : R.error ? null : h("div", {}, h("p", { class: "muted", textContent: SW.t("devices_readers_empty") }),
        h("a", { class: "btn", href: "#flash", textContent: SW.t("nav_flash_device") })),
    h("div", { class: "row devices__make" }, name, make), box,
    h("p", { class: "muted" }, SW.t("devices_readers_pointer"), " ", h("a", { href: "#flash", textContent: SW.t("nav_flash_device") })));
}
