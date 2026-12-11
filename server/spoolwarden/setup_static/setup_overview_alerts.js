// The Overview's two alert places: Running low card/dialog and Storage use panel.
import { h, api, S, hubText } from "./setup_core.js";
import { later } from "./setup_regions.js";
import { axt, axSize } from "./setup_alertbar.js";

const SW = globalThis.SW;
const LOW_CARD_ROWS = 5;
const lowHex = (c) => (/^#?[0-9A-Fa-f]{6}$/.test(String(c || "")) ? "#" + String(c).replace("#", "") : null);

const axLink = (href, text, cls) => h("a", {
  href,
  class: cls,
  textContent: text,
  on: { click: (e) => { const d = e.currentTarget.closest("dialog"); if (d) d.close(); } },
});

function lowRow(s) {
  const stock = s.last_one ? SW.status("needs_look", { small: true, text: axt("running_low_last_one") })
    : h("span", { class: "low__stock muted", textContent: axt("running_low_in_stock", { count: s.in_stock || 0 }) });
  return h("li", { class: "low__row", "data-spool": s.id },
    SW.swatch(lowHex(s.color)),
    h("div", { class: "low__text" },
      Object.assign(axLink(`#spools/${s.id}`, s.filament || SW.t("running_low_spool", { id: s.id }), "low__name"), { title: s.filament || "" }),
      h("span", { class: "low__meta muted" },
        h("span", { textContent: SW.t("running_low_spool", { id: s.id }) }),
        h("span", { class: "mono", textContent: SW.t("running_low_left", { grams: s.remaining_g }) }),
        s.location ? h("span", { textContent: s.location }) : null)),
    stock);
}

// Deliberate: a failed read leaves the card out (pinned by test_hub_alerts_overview); the running-low dialog at its address
// says why with Try again, and the Spools nav summary says "Not read".
export function ovLowCard() {
  const el = h("div", { class: "overview__low" });
  later(api("spools/low").then((d) => {
    const list = d.spools || [];
    if (!list.length) return;
    const more = list.length > LOW_CARD_ROWS;
    el.replaceChildren(h("section", { class: "card low", "aria-labelledby": "overview-low-title" },
      h("div", { class: "overview__head" }, h("h2", { id: "overview-low-title", textContent: axt("running_low_title") }),
        SW.status("needs_look", { small: true, text: String(list.length) })),
      h("ul", { class: "low__list" }, list.slice(0, LOW_CARD_ROWS).map(lowRow)),
      more ? h("div", { class: "actions" }, SW.btn(axt("running_low_show_all", { count: list.length }), {
        cls: "btn--ghost",
        action: "low-show-all",
        run: (e) => openPlace("running-low", e.currentTarget),
      })) : null));
  }, () => {}));
  return el;
}

async function lowBody(region) {
  const L = SW.loading(region, { thing: axt("running_low_title"), items: 3, onTry: () => lowBody(region), title: axt("alerts_low_error") });
  try {
    const d = await api("spools/low");
    const list = d.spools || [];
    L.done(list.length ? h("ul", { class: "low__list" }, list.map(lowRow)) : SW.empty({ icon: "spool", title: axt("running_low_empty") }),
      h("p", { class: "low__foot muted" }, axt("alerts_low_foot", { grams: d.threshold_g }), " ", axLink("#settings/alerts", axt("alerts_low_foot_link"))));
  } catch (e) {
    L.done(SW.errorState({ title: axt("alerts_low_error"), text: hubText(e.message), onTry: () => lowBody(region) }));
  }
}

export const ovStorageFix = () => h("div", { class: "actions" }, SW.btn(axt("alert_show_storage"), {
  action: "storage-show",
  run: (e) => openPlace("storage-use", e.currentTarget),
}));

function stuseWhere(it, keep) {
  const key = String(it.key || "");
  if (key === "backups") return axLink("#settings/backups", axt("storage_use_where_backups"), "btn");
  if (key === "photos") return keep == null ? null : h("span", { class: "muted", textContent: axt("storage_use_where_photos", { count: keep }) });
  if (key === "reader") return axLink("#settings/label-reader", axt("storage_use_where_reader"));
  return null;
}

function stuseBody(d, general) {
  const keep = general && general.values ? Number(general.values["intake.history_keep"] ?? 20) : null;
  const bars = (d.filesystems || []).map((f) => h("div", { class: "stuse__fs", "data-state": f.state },
    SW.progress({
      label: f.title,
      value: (f.percent_used || 0) / 100,
      valuetext: axt("alerts_storage_free", { free: axSize(f.free), total: axSize(f.total), percent: Math.round(f.percent_used) }),
      failed: f.state === "bad",
    }),
    h("p", { class: "stuse__line muted", textContent: axt("alerts_storage_free", { free: axSize(f.free), total: axSize(f.total), percent: Math.round(f.percent_used) }) })));
  const items = (d.items || []).map((it) => h("li", { class: "stuse__item", "data-key": it.key },
    h("span", { class: "stuse__title", textContent: it.title }), h("span", { class: "stuse__size mono", textContent: axSize(it.bytes) }),
    h("span", { class: "stuse__where" }, stuseWhere(it, keep))));
  return h("div", { class: "stuse__body" }, ...bars, items.length ? h("ul", { class: "stuse__items" }, items) : h("p", { class: "muted", textContent: axt("alerts_storage_empty") }));
}

function stuseFill(region) {
  const go = async () => {
    const L = region._loaded ? null : SW.loading(region, { thing: axt("storage_use_title"), items: 3, onTry: go, title: axt("storage_use_unreadable", { reason: "" }).trim() });
    try {
      let photosUnread = false;
      const [d, general] = await Promise.all([api("storage-use"), api("settings/general").catch(() => { photosUnread = true; return null; })]);
      if (L) L.done();
      region._loaded = true;
      region.replaceChildren(stuseBody(d, general), ...(photosUnread ? [h("p", { class: "muted", role: "status", textContent: axt("storage_use_photos_unread") })] : []));
    } catch (e) {
      if (L) L.done();
      region._loaded = false;
      region.replaceChildren(SW.errorState({ title: axt("storage_use_unreadable", { reason: "" }).trim(), text: hubText(e.message), onTry: go }));
    }
  };
  return go();
}

let axShown = null, axDlg = null;
export const AX_PLACES = {
  "running-low": (opener) => axDialog("running-low", axt("running_low_title"), (r) => lowBody(r), opener, false),
  "storage-use": (opener) => axDialog("storage-use", axt("storage_use_title"), (r) => stuseFill(r), opener, SW.phone()),
};

export function axDialog(place, title, fillFn, opener, asSheet) {
  if (axShown === place) return;
  axShown = place;
  const region = h("div", { class: "alerts__place", "data-place": place });
  const open = (d, op) => { axDlg = d; SW.openModal(d, op); };
  const done = () => {
    if (axShown === place) { axShown = null; axDlg = null; }
    if (location.hash.split("?")[0] === "#overview/" + place) history.replaceState(null, "", "#overview");
  };
  if (asSheet) open(SW.sheet({ title, body: region, onClose: done }), opener);
  else SW.ask({ kind: "info", wide: true, title, body: region, opener, open }).then(done);
  fillFn(region);
}

export function openPlace(place, opener) {
  if (location.hash !== "#overview/" + place) history.pushState(null, "", "#overview/" + place);
  AX_PLACES[place](opener);
}

function alertsPlace() {
  const [section, place] = location.hash.slice(1).split(/[/?]/);
  const here = section === "overview" && AX_PLACES[place] ? place : null;
  if (axShown && axShown !== here && axDlg) axDlg.close();
  if (here && S && !(S.enterprise && S.enterprise.login_required)) AX_PLACES[here]();      // not before the state is read and the person is signed in
}

globalThis.addEventListener("hashchange", alertsPlace);
document.addEventListener("sw:state-ready", alertsPlace);
