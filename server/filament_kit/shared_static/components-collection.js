// Spoolwarden shared components: collections, pagers, and detail regions.
import {
  $,
  $$,
  E,
  attr,
  doc,
  h,
  on,
  profile,
  renumber,
  store,
  t,
  up,
} from "./components-core.js";
import { announce } from "./components-core.js";
import { btn, result } from "./components-render.js";
import { dirtyGroups, leaveText } from "./components-forms.js";
import { leaveAsk, modal, openModal } from "./components-modal.js";

// ----- collection (6.1): sort, expand, live patch; markup as the design, components -----
export function collection(el, o = {}) {
  const headRow = $(".coll__head > .coll__row", el);
  if (headRow && $(".coll__sort", headRow) && !$(".coll__sortlabel", headRow))
    headRow.prepend(h("span", { class: "coll__sortlabel", "aria-hidden": "true", text: t("coll_sort_by") }));
  const items = () => $$(":scope > .coll__item", el);
  const number = el._number = () => {
    if (o.total == null) return;
    const shown = $$(".coll__row", el).filter((r) => !r.hidden && !r.parentElement.hidden);
    shown.forEach((r, i) => attr(r, "aria-rowindex", i ? i + 1 + (o.first || 0) : 1));
    attr(el, "aria-rowcount", o.total + 1 + shown.filter((r) => /--/.test(r.className)).length);
  };
  const sortBy = (col, dir, quiet) => {
    const head = $(`.coll__head [data-col="${CSS.escape(col)}"]`, el);
    if (!head) return;
    for (const c of $$(".coll__head [role=columnheader]", el)) attr(c, "aria-sort", c === head ? dir : null);
    const key = (it) => { const c = $(`.coll__row [data-col="${CSS.escape(col)}"]`, it); return c ? (c.dataset.sort || c.textContent).trim() : ""; };
    for (const it of items().sort((a, b) => key(a).localeCompare(key(b), "en", { numeric: true }) * (dir === "ascending" ? 1 : -1))) el.append(it);
    store.set("spoolwarden.sort." + o.name, col + ":" + dir);
    number();
    if (quiet) return;
    const text = t(dir === "ascending" ? "coll_sorted_ascending" : "coll_sorted_descending", { column: $(".coll__sort", head).firstChild.textContent.trim() });
    if (o.result) result(o.result, "info", text); else announce(text);
  };
  on(el, "click", (e) => {
    const s = e.target.closest(".coll__sort"), x = e.target.closest(".coll__expand");
    if (s) sortBy(s.dataset.sort, s.closest("[role=columnheader]").getAttribute("aria-sort") === "ascending" ? "descending" : "ascending");
    if (x) {
      const open = x.getAttribute("aria-expanded") !== "true", region = doc.getElementById(x.getAttribute("aria-controls"));
      if (!region) return;
      if (doc.body.hasAttribute("data-ai")) {
        const dirty = dirtyGroups().filter((g) => region.contains(g.form));
        const toggle = (isOpen) => { attr(x, "aria-expanded", String(isOpen)); renumber(region.closest(".coll__row--detail"), region.hidden = !isOpen); };
        if (open || !dirty.length) toggle(open);
        else leaveAsk(leaveText(dirty)).then((ok) => { if (ok) { for (const g of dirty) g.reset(); toggle(false); } });
      } else if (open) openDetail(region, { opener: x, focusTitle: profile().detail === "sheet" || profile().detail === "pane" });
      else closeDetail(region, { focus: false });
    }
  });
  const kept = (store.get("spoolwarden.sort." + o.name) || o.sort || "").split(":");
  if (kept[0]) sortBy(kept[0], kept[1] || "ascending", true); else number();
  if (o.emptyPane && $(".coll__row--detail", el) && !$(".coll__pane-empty", el))
    el.append(h("div", { class: "coll__pane-empty empty", "aria-hidden": "true" }, E("p", "empty__text", o.emptyPane)));
  return {
    sortBy, number,
    patch(id, col, content) {
      const it = $(`.coll__item[data-id="${CSS.escape(id)}"]`, el), cell = it && $(`.coll__row [data-col="${col}"]`, it);
      if (!cell || cell.contains(doc.activeElement)) return false;
      const key = $(".coll__key", cell);
      cell.replaceChildren(...(key ? [key] : []), content);
      return true;
    },
  };
}

export const pager = (o) => h("nav", { class: "coll__pager", "aria-label": t("coll_pages_label") },
  E("span", "mono", t("common_pager_range", { from: o.from, to: o.to, total: o.total })),
  [[o.page - 1, "common_previous"], [o.page + 1, "common_next"]].map(([p, key]) => (p >= 1 && p <= o.pages
    ? btn(t(key), { run: () => { o.go(p); announce(t("common_page_of", { page: p, pages: o.pages })); } }) : null)));

// ----- detail region and its hosts (6.2) -----
const HOSTS = { "detail-host": "sheet sheet--detail", "drawer-host": "dialog dialog--drawer", "form-host": "dialog dialog--wide" };

function host(id) {
  let el = doc.getElementById(id);
  if (!el) doc.body.append(el = h("dialog", { class: HOSTS[id], id }));
  if (el._wired) return el;
  el._wired = modal(el, { scrim: true });
  on(el, "cancel", (e) => { const r = $(".detail", el); if (r && $('form[data-state="dirty"]', r)) { e.preventDefault(); closeDetail(r); } });
  return el;
}

function closeNow(region, o = {}) {
  const dlg = region.closest("dialog"), row = region.closest(".coll__row--detail"), x = $(`[aria-controls="${region.id}"]`);
  if (dlg) { dlg.close(); return true; }
  region.hidden = true;
  const it = region.closest(".coll__item");
  if (it) attr(it, "aria-current", null);
  if (row) renumber(row, true);
  if (x) { attr(x, "aria-expanded", "false"); if (o.focus !== false) x.focus(); }
  region.dispatchEvent(new CustomEvent("sw:detail-close", { bubbles: true }));
  return true;
}

export function openDetail(region, o = {}) {
  const p = profile().detail, row = region.closest(".coll__row--detail"), x = $(`[aria-controls="${region.id}"]`);
  const hostId = p === "sheet" ? "detail-host" : row || p === "pane" ? null : p === "card" ? "form-host" : "drawer-host";
  if (!hostId) {
    if (p === "pane") {
      const prev = $$(".coll__row--detail .detail:not([hidden])").find((r) => r !== region);
      if (prev) {
        if (dirtyGroups().some((g) => prev.contains(g.form))) { closeDetail(prev, { focus: false }).then((ok) => { if (ok) openDetail(region, o); }); return; }
        closeNow(prev, { focus: false });
      }
      const it = region.closest(".coll__item");
      if (it) attr(it, "aria-current", "true");
    }
    if (row) { renumber(row, false); if (x) attr(x, "aria-expanded", "true"); }
    region.hidden = false;
  } else {
    const dlg = host(hostId), prev = dlg.open && $(".detail", dlg);
    if (prev && prev !== region) {
      if (dirtyGroups().some((g) => prev.contains(g.form))) { closeDetail(prev, { focus: false }).then((ok) => { if (ok) openDetail(region, o); }); return; }
      closeNow(prev, { focus: false });
    }
    if (prev === region) return;
    const home = [region.parentNode, region.nextSibling];
    if (row) renumber(row, true);
    if (x) attr(x, "aria-expanded", "true");
    dlg.append(region); region.hidden = false;
    attr(dlg, "aria-labelledby", region.getAttribute("aria-labelledby"));
    attr(dlg, "aria-label", region.getAttribute("aria-labelledby") ? null : region.getAttribute("aria-label"));
    on(dlg, "close", () => {
      region.hidden = true;
      if (home[0].isConnected) home[0].insertBefore(region, home[1]);
      const btnEl = $(`[aria-controls="${region.id}"]`);
      if (btnEl) attr(btnEl, "aria-expanded", "false");
      if (o.opener && !o.opener.isConnected && btnEl) btnEl.focus({ preventScroll: true });
      region.dispatchEvent(new CustomEvent("sw:detail-close", { bubbles: true }));
    }, { once: true });
    openModal(dlg, o.opener);
  }
  const tt = $(".detail__title", region);
  if (tt && o.focusTitle !== false) tt.focus({ preventScroll: true });
}

export async function closeDetail(region, o = {}) {
  const dirty = dirtyGroups().filter((g) => region.contains(g.form));
  if (dirty.length && !(await leaveAsk(leaveText(dirty)))) return false;
  for (const g of dirty) g.reset();
  return closeNow(region, o);
}

on(doc, "click", (e) => {
  const d = up(e, ".detail__close, .detail__back");
  if (d) closeDetail(d.closest(".detail"));
});

on(doc, "keydown", (e) => {
  if (e.key !== "Escape" || profile().detail !== "pane" || $("dialog[open]")) return;
  const r = e.target.closest(".coll__row--detail .detail:not([hidden])") || $(".coll__row--detail .detail:not([hidden])");
  if (r && (r.contains(doc.activeElement) || matchMedia("(max-width: 1024px)").matches)) { e.preventDefault(); closeDetail(r); }
});
