// Spoolwarden shared components: navigation shell, mobile drill-down, and "more" sheet.
import {
  $,
  $$,
  E,
  attr,
  conf,
  doc,
  focusTitle,
  h,
  on,
  phone,
  profile,
  reduced,
  sec,
  t,
  uid,
} from "./components-core.js";
import { appearanceMenu, iconBtn } from "./components-render.js";
import { openModal, sheet } from "./components-modal.js";
import { closeDetail } from "./components-collection.js";

const panes = () => profile().nav === "list" && phone();
const listNow = () => panes() && !!(history.state && history.state.swList);
if (panes() && !location.hash.slice(1)) history.replaceState({ ...history.state, swList: true }, "");

function updateMoreButton(more, cur, hidden) {
  if (!more) return;
  const inMore = cur && hidden().includes(cur.closest("li")), mc = $(".nav__more-current", more);
  const lbl = cur && ($(".nav__label-full", cur) || $(".nav__label", cur));
  const name = lbl ? [...lbl.childNodes].filter((n) => n.nodeType === 3 || !n.classList?.contains("sr")).map((n) => n.textContent).join("").trim() : "";
  if (mc) mc.textContent = inMore ? ", " + name : "";
  attr(more, "data-state", inMore ? "current" : null);
  attr(more, "aria-label", inMore ? t("nav_more_current", { section: name }) : null);
}

function wireShellMore(nav, more, hidden) {
  if (!more) return;
  attr(more, "aria-expanded", "false");
  on(more, "click", () => {
    const body = h("nav", { class: "sheet__body nav nav--sheet", "aria-label": t("nav_more_sections") });
    for (const ul of $$(".nav__group", nav)) {
      const lis = [...ul.children].filter((li) => hidden().includes(li)), hid = uid("more");
      if (lis.length) body.append(h("h3", { class: "nav__heading", id: hid, text: doc.getElementById(ul.getAttribute("aria-labelledby")).textContent }),
        h("ul", { class: "nav__group", "aria-labelledby": hid }, lis.map((li) => {
          const c = li.cloneNode(true);
          on($("a", c), "click", () => { dlg._noReturn = true; dlg.close(); });
          return c;
        })));
    }
    const dlg = sheet({ title: t("nav_more_sections"), body: [], onClose: () => attr(more, "aria-expanded", "false") });
    $(".sheet__body", dlg).replaceWith(body);
    attr(more, "aria-expanded", "true");
    openModal(dlg, more);
    const first = $("a", body); if (first) first.focus();
  });
}

// ----- the shell (2.1 to 2.5): shell({hub, home, titleOf(section), onSection(section)}) -----
export function shell(o = {}) {
  const nav = $(".nav"), more = $(".nav__more", nav), frame = nav.parentElement, topbar = $(".topbar", frame);
  let last = "", drawn = false, via = false, offSet = null;
  if (o.hub != null) conf.hub = o.hub;
  const section = () => location.hash.slice(1).split(/[/?]/)[0] || o.home || "";
  const hidden = () => $$(".nav__group > li", nav).filter((li) => li.offsetParent === null);
  const paint = (focus, off) => {
    if (off !== undefined || o.off) offSet = new Set(off !== undefined ? off : o.off());
    const list = listNow();
    let cur = null;
    via = !list && (drawn || via); drawn = list; attr(frame, "data-drill", list ? "list" : "page");
    if (!list) last = section();
    for (const a of $$(".nav__group .nav__item", nav)) {
      const is = !list && a.hash === "#" + section(); attr(a, "aria-current", is ? "page" : null); if (is) cur = a;
      if (offSet) {
        const isOff = offSet.has(a.hash.slice(1)), lbl = $(".nav__label", a), was = lbl && $(".sr", lbl);
        attr(a, "data-state", isOff ? "off" : null);
        if (isOff && !was && lbl) lbl.append(E("span", "sr", t("nav_off_suffix")));
        else if (!isOff && was) was.remove();
      }
    }
    updateMoreButton(more, cur, hidden);
    const h1 = $("main h1"), page = o.titleOf ? o.titleOf(section()) : h1 ? h1.textContent.trim() : "";
    if (page) doc.title = t("shell_title", { page, hub: conf.hub });
    if (focus) list ? ($(`.nav__group .nav__item[href="#${last}"]`, nav) || $(".nav__group .nav__item", nav)).focus() : focusTitle();
  };
  on(window, "hashchange", (e) => {
    const changed = sec(e.oldURL) !== sec(e.newURL);
    if (changed) { const d = $("#detail-host[open] .detail"); if (d) closeDetail(d, { focus: false }); }
    if (o.onSection) o.onSection(section(), changed);
    paint(changed);
  });
  on(window, "popstate", () => { if (listNow() !== drawn) paint(true); });
  on(nav, "click", (e) => {
    const a = e.target.closest(".nav__item");
    if (a && listNow() && a.hash === location.hash) { e.preventDefault(); history.pushState(null, "", a.href); paint(true); return; }
    if (a && a.hash === location.hash) window.scrollTo({ top: 0, behavior: reduced() ? "auto" : "smooth" });
  });
  if (topbar) topbar.prepend(iconBtn("chevron", t("common_back"), { cls: "topbar__back", run: () => {
    const x = $('.shell__main .coll__expand[aria-expanded="true"]');
    if (x) { x.click(); x.focus(); } else if (via) history.back(); else { history.replaceState({ swList: true }, ""); paint(true); }
  } }));
  wireShellMore(nav, more, hidden);
  on(doc, "focusin", (e) => { if (phone() && e.target.matches("input:not([type=checkbox]):not([type=radio]), textarea, select")) nav.dataset.state = "hidden"; });
  on(doc, "focusout", () => attr(nav, "data-state", null));
  matchMedia("(max-width: 600px)").addEventListener("change", () => paint(false));
  for (const b of $$(".appearance--menu")) appearanceMenu(b);
  paint(false);
  return { paint };
}
