// Recently Added tab: list, filter, detail rows, and navigation.
import { SW, api, fill, h, hubGroup, isHubGone, note, resultLine, tt } from "./app-core.js";
import { askGroup, hp, loadCorr, photoUrl, revisions, viewGroup, viewer } from "./app-recent-corr.js";
import { histMark, readShare, recAge, recNames, recSource, recSpools, recSummary, recToCheck, recWhen, sharing } from "./app-recent-helpers.js";

const listThumb = (r) => (r.photos
  ? h("span", { class: "thumb" }, h("img", { class: "thumb__img", alt: "", loading: "lazy", src: photoUrl(r.id, 1, true) }),
    r.photos > 1 ? h("span", { class: "thumb__count mono", "aria-hidden": "true", textContent: String(r.photos) }) : null)
  : h("span", { class: "thumb thumb--none" }, SW.icon("camera", "icon--s"), h("span", { class: "sr", textContent: SW.t("photo_none") })));

function buildDetail(r, name, records) {
  const id = r.id, at = records.findIndex((x) => x.id === id);
  const step = (to) => () => { if (to) location.hash = "#recent/" + to.id; };
  const newer = SW.iconBtn("chevron", SW.t("recent_newer_addition"), { cls: "recent__newer", run: step(records[at - 1]) });
  const older = SW.iconBtn("chevron", SW.t("recent_older_addition"), { cls: "recent__older", run: step(records[at + 1]) });
  if (!records[at - 1]) newer.setAttribute("aria-disabled", "true");
  if (!records[at + 1]) older.setAttribute("aria-disabled", "true");
  const reg = h("section", { class: "detail", id: "detail-" + id, "aria-labelledby": `detail-${id}-title`, hidden: true },
    h("header", { class: "detail__head" },
      SW.iconBtn("chevron", SW.t("detail_back", { name: SW.t("nav_recently_added") }), { cls: "detail__back" }),
      h("h2", { class: "detail__title", id: `detail-${id}-title`, tabindex: "-1", textContent: name }),
      h("span", { class: "recent__state" }, histMark(r.state)), newer, older,
      SW.iconBtn("close", SW.t("detail_close", { name }), { cls: "detail__close" })),
    h("p", { class: "page-head__meta" }, h("time", { class: "mono", datetime: r.at, textContent: recWhen(r.at) }),
      h("span", { textContent: recSource(r) }),
      r.spools.length ? h("span", { class: "mono" }, ...r.spools.flatMap((s, i) => [
        i ? ", " : null, h("a", { href: "#spools/" + s.spool_id, textContent: SW.t("spool_title", { id: s.spool_id }) }),
      ])) : h("span", { class: "mono", textContent: SW.t("recent_no_spools") })));
  reg._body = h("div");
  reg.append(reg._body);
  return reg;
}

export function historyTab(onPaintShell) {
  const intro = h("p", { class: "muted" }), missing = h("div");
  let listAt = 0, shareOn = false, records = [], reader = false, keep = 0, addr = "", ready = Promise.resolve(), recFilter = "all";
  const list = hubGroup(h("div"), () => listAt);
  const corrLink = h("p", { class: "recent__corr", hidden: true });
  const corr = h("section", { class: "corr", hidden: true });
  const dirtySlots = () => [...list.querySelectorAll(".coll__item")].flatMap((it) => (it._reg && it._reg._ctx ? it._reg._ctx.slots.filter((s) => s.dirty()) : []));
  const refreshBtn = SW.iconBtn("refresh", SW.t("common_refresh"), { action: "refresh-recent", run: () => { if (!dirtySlots().length) ready = load(); } });
  const el = h("section", { class: "hidden" }, h("div", { class: "row spaced" }, intro, refreshBtn), corrLink, missing, list, corr);
  const item = (id) => list.querySelector(`.coll__item[data-id="${CSS.escape(id)}"]`);

  const ctx = { isShareOn: () => shareOn, applied };

  async function loadShare() {
    const d = await readShare();
    shareOn = sharing();
    const n = Number(d && d.count) || 0;
    if (!d || !(shareOn || n > 0)) { corrLink.hidden = true; corrLink.replaceChildren(); return; }
    corrLink.replaceChildren(h("a", { href: "#recent/corrections", textContent: tt(shareOn ? "corr_link_on" : "corr_link_waiting", { count: n }) }));
    corrLink.hidden = false;
  }
  function applyFilter(root = list) {
    for (const it of root.querySelectorAll(".coll__item")) it.hidden = recFilter === "check" && !recToCheck(records.find((r) => r.id === it.dataset.id) || {});
  }
  function setFilter(v) {
    recFilter = v; applyFilter();
    const radio = list.querySelector(`.segmented__input[value="${v}"]`);
    if (radio) radio.checked = true;
    if (addr && (item(addr) || {}).hidden) location.hash = "#recent";
  }
  function row(r) {
    const id = r.id, name = recNames(r.spools);
    const cell = (c, prio, ...kids) => h("div", { class: "coll__cell", role: "cell", "data-col": c, "data-prio": prio }, ...kids);
    const x = h("button", { class: "btn btn--ghost btn--icon coll__expand", type: "button", "aria-expanded": "false", "aria-controls": "detail-" + id,
      "aria-label": SW.t("detail_for", { name }) }, SW.icon("chevron"));
    const main = h("div", { class: "coll__row", role: "row" }, cell("expand", "1", x), cell("visual", "1", listThumb(r)),
      cell("title", "1", h("a", { class: "coll__title", href: "#recent/" + id, textContent: name }),
        h("span", { class: "coll__sub" }, recSource(r), " · ", h("time", { datetime: r.at, title: recWhen(r.at), textContent: recAge(r.at) })), recSummary(r)),
      cell("status", "1", histMark(r.state)), cell("spool", "2", h("span", { class: "mono", textContent: recSpools(r.spools.map((s) => s.spool_id)) })));
    const reg = buildDetail(r, name, records);
    const it = h("div", { class: "coll__item", role: "rowgroup", "data-id": id }, main,
      h("div", { class: "coll__row coll__row--detail", role: "row", hidden: true }, h("div", { class: "coll__cell", role: "cell", "aria-colspan": "5" }, reg)));
    it._reg = reg;
    main.addEventListener("click", (e) => { if (!e.target.closest("a, button")) location.hash = "#recent/" + id; });
    return it;
  }
  function table() {
    const col = (name, label, hidden) => h("div", { class: "coll__cell", role: "columnheader", "data-col": name }, h("span", { class: hidden ? "sr" : "", textContent: label }));
    const box = h("div", { class: "coll coll--recent", role: "table", "aria-label": SW.t("nav_recently_added") },
      h("div", { class: "coll__head", role: "rowgroup" }, h("div", { class: "coll__row", role: "row" },
        col("expand", SW.t("common_details"), true), col("visual", SW.t("recent_col_photo")), col("title", SW.t("recent_col_added")),
        col("status", SW.t("common_field_state")), col("spool", SW.t("recent_col_spool")))), ...records.map(row));
    SW.collection(box, { name: "recent" });
    new MutationObserver((ms) => {
      for (const m of ms) {
        const x = m.target, it = x.closest(".coll__item");
        if (!it || !x.matches(".coll__expand")) continue;
        const id = it.dataset.id, shown = x.getAttribute("aria-expanded") === "true";
        if (shown) { ensure(it); if (location.hash !== "#recent/" + id) location.hash = "#recent/" + id; }
        else if (location.hash === "#recent/" + id) location.hash = "#recent";
      }
    }).observe(box, { subtree: true, attributes: true, attributeFilter: ["aria-expanded"] });
    return box;
  }
  function listView() {
    const conf = records.some((r) => r.confidence !== undefined);
    if (!conf) recFilter = "all";
    const box = table();
    if (!conf) return box;
    const bar = SW.segmented({ legend: SW.t("recent_col_filament"), legendSr: true, name: "recent-filter", value: recFilter,
      options: [{ value: "all", label: SW.t("recent_filter_all", { count: records.length }) },
        { value: "check", label: SW.t("recent_filter_check", { count: records.filter(recToCheck).length }) }] });
    bar.addEventListener("change", (e) => { setFilter(e.target.value); });
    applyFilter(box);
    return h("div", {}, h("div", { class: "coll__toolbar" }, bar), box);
  }
  async function load() {
    missing.replaceChildren();
    await fill(list, SW.t("nav_recently_added"), async () => {
      const d = await api("history");
      listAt = Date.now(); records = d.records; reader = !!d.ai; keep = d.keep; loadShare();
      intro.textContent = SW.t("recent_intro", { count: d.keep, size: SW.t("recent_size_mb", { value: (d.photo_bytes / 1048576).toFixed(1) }) });
      return records.length ? listView() : SW.empty({ icon: "recent", title: SW.t("recent_empty_title"), text: SW.t("recent_empty_text") });
    });
  }
  function slotFor(c, s) {
    const slot = { s, g: null, group: null, say: () => {} };
    slot.dirty = () => !!(slot.g && slot.group.isConnected && slot.g.dirty());
    slot.show = () => { slot.g = null; slot.set(viewGroup(ctx, c, slot)); if (c.syncAccept) c.syncAccept(); };
    slot.set = (g) => { if (slot.group) slot.group.replaceWith(g); slot.group = g; if (c.syncAccept) c.syncAccept(); };
    slot.group = viewGroup(ctx, c, slot);
    return slot;
  }
  function recordBody(c) {
    const { id, rec } = c;
    const photos = hubGroup(h("div", { class: "group" }, h("div", { class: "group__head" },
      h("h3", { class: "group__title" }, SW.t("recent_record_photos"), " ", h("span", { class: "mono", textContent: String(rec.photos) }))),
      h("div", { class: "group__body" }, rec.photos
        ? h("div", { class: "photos" }, ...Array.from({ length: rec.photos }, (_, i) => {
          const b = h("button", { class: "thumb thumb--m", type: "button", "aria-label": SW.t("photo_enlarge", { number: i + 1, total: rec.photos }) },
            h("img", { class: "thumb__img", alt: "", loading: "lazy", src: photoUrl(id, i + 1, true) }));
          b.addEventListener("click", () => viewer(c, i + 1, b));
          return b;
        }))
        : h("span", { class: "thumb thumb--none" }, SW.icon("camera", "icon--s"), h("span", { class: "sr", textContent: SW.t("photo_none") })))));
    c.slots = rec.saved.map((s) => slotFor(c, s)); c.reg._ctx = c; revisions(ctx, c);
    return [h("div", { class: "detail__body" }, h("div", { class: "detail__section" }, photos, ...c.slots.map((s) => s.group)),
      h("div", { class: "detail__section" }, ...(reader ? c.slots.map((s) => askGroup(ctx, c, s)) : [note("info", SW.t("recent_ask_off"))]),
        hubGroup(h("div", { class: "group" }, h("div", { class: "group__head" }, h("h3", { class: "group__title", id: `rev-${id}`, tabindex: "-1" }, SW.t("revision_heading"), " ", c.count)),
          h("div", { class: "group__body" }, c.list, c.res)))))];
  }
  function applied(c, r, force) {
    c.rec = r;
    if (r.saved.length !== c.slots.length) { c.reg._body.replaceChildren(...recordBody(c)); }
    else for (const slot of c.slots) {
      const now = r.saved.find((x) => x.item === slot.s.item);
      if (now && (slot === force || (JSON.stringify(now) !== JSON.stringify(slot.s) && !slot.dirty()))) { slot.s = now; slot.show(); }
    }
    revisions(ctx, c);
    const it = item(c.id), rec = records.find((x) => x.id === c.id);
    if (rec) { rec.state = r.state; rec.spools = r.spools; }
    if (it) {
      for (const el2 of [...it.querySelectorAll('[data-col="status"]'), ...it._reg.querySelectorAll(".recent__state")]) el2.replaceChildren(histMark(r.state));
      const nm = recNames(r.spools);
      it.querySelector(".coll__title").textContent = it._reg.querySelector(".detail__title").textContent = nm;
      it.querySelector(".coll__expand").setAttribute("aria-label", SW.t("detail_for", { name: nm }));
      it.querySelector('[data-col="spool"] .mono').textContent = recSpools(r.spools.map((s) => s.spool_id));
    }
  }
  const leaveOk = async () => {
    const ds = dirtySlots();
    return !ds.length || SW.leaveAsk(ds.map((s, i) => SW.t(i ? "form_leave_next" : "form_leave_first", { count: s.g.changed().length, group: recSpools(s.s.spool_ids) })).join(", "));
  };
  const goneNote = () => h("div", {}, note("warn", SW.t("recent_not_found", { keep })),
    h("p", {}, SW.btn(SW.t("recent_back_to_list"), { action: "back", run: async () => { if (!(await leaveOk())) return; location.hash = "#recent"; ready = load(); } })));
  const ensure = (it) => { const reg = it._reg; if (!reg._loaded) { reg._loaded = true; loadRecord(it.dataset.id, reg); } };
  async function loadRecord(id, reg) {
    await fill(reg._body, SW.t("nav_recently_added"), async () => {
      let rec;
      try { rec = await api(hp(id)); } catch (e) { if (e instanceof SW.HubError && e.status === 404) return goneNote(); throw e; }
      return recordBody({ id, rec, reg, slots: [], res: resultLine(), list: h("div"), count: h("span", { class: "mono" }) });
    }, { items: 2 });
  }
  function showCorr(on) {
    intro.hidden = list.hidden = missing.hidden = on; corrLink.hidden = on || !corrLink.firstChild; corr.hidden = !on;
    if (on) loadCorr(corr, () => records); else corr.replaceChildren();
  }
  async function open(id) {
    let it = item(id);
    if (it && it.hidden) { setFilter("all"); it = item(id); }
    if (!it) { missing.replaceChildren(goneNote()); return; }
    const reg = it._reg;
    if (reg.hidden) SW.openDetail(reg, { opener: it.querySelector(".coll__expand"), focusTitle: false });
    ensure(it); it.scrollIntoView({ block: "start" }); reg.querySelector(".detail__title").focus({ preventScroll: true });
    if (onPaintShell) onPaintShell();
  }
  async function go(rest) {
    missing.replaceChildren();
    if (rest === "corrections") { const was = addr && item(addr); addr = ""; if (was && !was._reg.hidden) await SW.closeDetail(was._reg); showCorr(true); return; }
    if (!corr.hidden) showCorr(false);
    if (!rest) { const was = addr && item(addr); addr = ""; if (was && !was._reg.hidden) await SW.closeDetail(was._reg); return; }
    const was = addr && addr !== rest && item(addr); addr = rest;
    if (was && !was._reg.hidden) await SW.closeDetail(was._reg);
    await ready; await open(rest);
  }
  const title = () => {
    let id = "";
    try { id = decodeURIComponent(location.hash.split("/")[1] || ""); } catch {}
    const r = records.find((x) => x.id === id);
    return r && r.spools.length ? recSpools(r.spools.map((x) => x.spool_id)) : "";
  };
  return { el, go, title, enter(rest) { if (!dirtySlots().length && !(isHubGone() && records.length)) ready = load(); return go(rest); }, leave() { addr = ""; } };
}
