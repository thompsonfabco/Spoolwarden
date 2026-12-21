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

// A label breaks between words first. Inside a word it breaks only at the points the catalogue gives, with a hyphen,
// and only where the word alone is wider than its place: each word is its own inline box (components.css).
// The parts of a hyphenated word are plain inline text in one box, so its name and Find in page read it as one word.
function markWordBreaks(nav) {
  const points = new Map(t("nav_hyphenation").split(" ").map((word) => [word.replaceAll("-", ""), word.split("-")]));
  const fill = (box, word) => {
    const parts = points.get(word.replace("-", "")) || [word];
    parts.forEach((part, i) => box.append(...(i ? [E("span", "nav__break")] : []), part));
    if (parts[0] !== word && word.endsWith("-")) box.append("-");
    return box;
  };
  const wrap = (word) => {
    const parts = word.match(/[^-]+-?|-/g), box = E("span", "nav__word");
    if (parts.length === 1) return fill(box, word);
    for (const part of parts) {
      const turn = E("span");      // holds the new line before a part that breaks inside
      turn.style.whiteSpace = "pre";
      box.append(turn, fill(h("span", { data: { part: "" } }), part));
    }
    return box;
  };
  for (const label of $$(".nav__group .nav__label", nav)) {
    for (const node of [...($(".nav__label-full", label) || label).childNodes].filter((n) => n.nodeType === 3)) {
      node.replaceWith(...(node.data.match(/\s+|\S+/g) || []).map((piece) => (piece.trim() ? wrap(piece) : piece)));
    }
  }
}

// A part of a hyphenated word that fits its place stays whole. A wider one starts on its own line and breaks inside.
function fitParts(nav) {
  for (const part of $$("[data-part]", nav)) {
    const turn = part.previousElementSibling, item = part.closest(".nav__item");
    const set = (space, cls) => { part.style.whiteSpace = space; turn.className = cls; };
    set("nowrap", "");
    const place = part.parentElement.getBoundingClientRect();
    const right = Math.min(place.right, item.getBoundingClientRect().right - parseFloat(getComputedStyle(item).paddingRight));
    if (phone() || !place.width) set("", "");
    else if (part.getBoundingClientRect().width > right - place.left + 0.5) set("", turn.previousElementSibling ? "nav__turn" : "");
  }
}

// Respond to reflow, never to scrolling. The rail, the sidebar and the list scroll on their own,
// while Palette pills join the document flow on short screens.
function keepNavFocusVisible(nav, topbar) {
  let left = false;      // a person scrolled the focused item out of view: reflow leaves it there
  const hiddenBy = (item) => {
    const own = profile().nav !== "pills", box = item.getBoundingClientRect(), clip = own ? nav.getBoundingClientRect() : null;
    const top = own ? Math.max(0, clip.top)
      : topbar && getComputedStyle(topbar).position === "sticky" ? topbar.getBoundingClientRect().bottom : 0;
    const bottom = own ? Math.min(innerHeight, clip.bottom) : innerHeight;
    return box.top < top ? box.top - top : Math.max(0, box.bottom - bottom);
  };
  const focused = () => {
    const item = doc.activeElement;
    return nav.contains(item) && item.matches(".nav__item:focus-visible") && !phone() ? item : null;
  };
  const reveal = () => {
    const item = focused(), delta = item ? hiddenBy(item) : 0;
    if (Math.abs(delta) <= 1) left = false;      // it shows again, so the next reflow keeps it in view
    if (delta && !left) (profile().nav === "pills" ? window : nav).scrollBy({ top: delta, behavior: "instant" });
  };
  // Reflow reveals the item before the next scroll event, so an item hidden at a scroll event was scrolled away.
  const noteScroll = () => { const item = focused(); left = !!item && Math.abs(hiddenBy(item)) > 1; };
  on(nav, "scroll", noteScroll, { passive: true });
  on(window, "scroll", noteScroll, { passive: true });
  on(nav, "focusin", () => { left = false; });
  on(window, "resize", reveal);
  // The list look takes the scroll bar out of its side space, so a label keeps its width when the list starts to scroll.
  const groups = $$(".nav__group", nav);
  const takeBarFromSide = () => {
    const { borderRightWidth, paddingRight } = getComputedStyle(nav), bar = nav.offsetWidth - nav.clientWidth - parseFloat(borderRightWidth);
    for (const group of groups) group.style.marginRight = profile().nav === "list" && bar > 0 ? -Math.min(bar, parseFloat(paddingRight)) + "px" : "";
  };
  // A preceding group can grow without resizing the fixed-height rail.
  if (typeof ResizeObserver !== "undefined") {
    let queued = false;      // a pass is waiting for the next frame: changes made while the observer reports would loop
    const observer = new ResizeObserver(() => {
      if (queued) return;
      queued = true;
      requestAnimationFrame(() => { queued = false; takeBarFromSide(); fitParts(nav); reveal(); });
    });
    observer.observe(nav);
    for (const group of groups) observer.observe(group);
  }
}

// ----- the shell (2.1 to 2.5): shell({hub, home, titleOf(section), onSection(section)}) -----
export function shell(o = {}) {
  const nav = $(".nav"), more = $(".nav__more", nav), frame = nav.parentElement, topbar = $(".topbar", frame);
  // The bar sticks only while it has one row. What sticks below it starts at the bar's real height (--top there); when the
  // bar has more rows it scrolls away, and --top is what of it still shows.
  if (topbar && typeof ResizeObserver !== "undefined") {
    const below = [nav, $(".shell__main", frame)];
    let wrapped = false;      // the bar has more than one row
    const place = () => {
      const box = topbar.getBoundingClientRect(), pad = parseFloat(getComputedStyle(topbar).paddingTop);
      const height = Math.max(0, (wrapped ? box.bottom : box.height) - pad);
      for (const el of below) if (el) el.style.setProperty("--top", height + "px");
    };
    on(window, "scroll", () => { if (wrapped) place(); }, { passive: true });
    new ResizeObserver(() => requestAnimationFrame(() => {
      const boxes = $$(":scope > :not(.topbar__tools), .topbar__tools > *, .segmented__option", topbar)
        .map((el) => el.getBoundingClientRect()).filter((box) => box.height > 8);
      // controls under one another, or a bar twice its height: a brand squeezed into a narrow column is several rows too
      wrapped = Math.max(...boxes.map((box) => box.top)) >= Math.min(...boxes.map((box) => box.bottom))
        || topbar.offsetHeight > 2 * parseFloat(getComputedStyle(topbar).minHeight);
      attr(frame, "data-bar", wrapped ? "wrapped" : null);
      place();
    })).observe(topbar, { box: "border-box" });
  }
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
  markWordBreaks(nav);
  wireShellMore(nav, more, hidden);
  keepNavFocusVisible(nav, topbar);
  on(doc, "focusin", (e) => { if (phone() && e.target.matches("input:not([type=checkbox]):not([type=radio]), textarea, select")) nav.dataset.state = "hidden"; });
  on(doc, "focusout", () => attr(nav, "data-state", null));
  matchMedia("(max-width: 600px)").addEventListener("change", () => paint(false));
  for (const b of $$(".appearance--menu")) appearanceMenu(b);
  paint(false);
  return { paint };
}
