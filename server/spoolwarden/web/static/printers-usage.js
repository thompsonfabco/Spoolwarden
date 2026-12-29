// Printer filament-used section: 7-day list, monthly table + SVG bar chart, CSV download, undo, and the answer to an uncertain deduction.
import { SW, fill, h, needsHub, resultLine } from "./app-core.js";
import { enc, pj, sheetAsk, spoolTitle, stamp, t } from "./printers-helpers.js";

const SVGNS = "http://www.w3.org/2000/svg";
const svg = (tag, attrs, ...kids) => {
  const e = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, String(v));
  e.append(...kids.filter(Boolean));
  return e;
};
const gramsWords = (grams) => (grams >= 1000 ? t("analytics_kilograms", { kg: (grams / 1000).toFixed(2) }) : t("analytics_grams", { grams: Math.round(grams) }));
const monthName = (key, long) => { const [y, m] = key.split("-").map(Number); return new Date(Date.UTC(y, m - 1, 15)).toLocaleDateString(undefined, { month: long ? "long" : "short", timeZone: "UTC" }); };

function downloadUsage(g, days) {
  const a = window.SW_HISTORY.downloadLink("usage", "", `printer=${enc(g.id)}&days=${days}`);
  a.hidden = true;
  document.body.append(a);
  a.click();
  a.remove();
}

function usageMenu(g) {
  if (!window.SW_HISTORY) return null;
  const more = SW.iconBtn("more", t("live_usage_more"), { cls: "pused__more", action: "usage-more" });
  SW.menu(more, () => [{ heading: t("live_download_csv") },
    ...[[7, "activity_csv_7"], [30, "activity_csv_30"], [365, "activity_csv_365"]].map(([days, key]) => ({ label: t(key), icon: "download", action: "download-csv-" + days, run: () => downloadUsage(g, days) }))],
    { label: t("live_usage_more") });
  return more;
}

function lastTwelve(months) {
  const now = new Date(), key = (y, m) => `${y}-${String(m).padStart(2, "0")}`;
  let end = key(now.getFullYear(), now.getMonth() + 1);
  for (const m of months) if (String(m.month) > end) end = String(m.month);
  let [y, mo] = end.split("-").map(Number);
  const got = new Map(months.map((m) => [String(m.month), Number(m.grams) || 0])), out = [];
  for (let i = 0; i < 12; i++) { const k = key(y, mo); out.unshift({ month: k, grams: got.get(k) || 0 }); if (--mo === 0) { mo = 12; y--; } }
  return out;
}

function monthBars(g, months, capId) {
  const rows = lastTwelve(months), top = Math.max(0, ...rows.map((r) => r.grams)), most = rows.find((r) => r.grams === top);
  const W = Math.max(480, Math.round(g.usageBox.clientWidth) || 600), slot = W / 12, flat = slot < 56;
  const room = 100, head = flat ? 58 : 22, base = head + room, H = base + 34, bw = Math.max(8, Math.min(44, slot - 6));
  const bars = rows.map((r, i) => {
    const cx = slot * i + slot / 2, hgt = top ? Math.max(2, Math.round((r.grams / top) * room)) : 2, y = base - hgt, jan = r.month.endsWith("-01");
    return svg("g", { class: "pused__bar-month", "aria-hidden": "true", "data-month": r.month },
      svg("rect", { x: cx - bw / 2, y, width: bw, height: hgt, fill: "var(--accent)" }),
      svg("text", { class: "mono", x: flat ? cx + 4 : cx, y: y - 6, "text-anchor": flat ? "start" : "middle", "font-size": 12, fill: "var(--text)",
        ...(flat ? { transform: `rotate(-90 ${cx + 4} ${y - 6})` } : {}) }, gramsWords(r.grams)),
      svg("text", { x: cx, y: base + 14, "text-anchor": "middle", "font-size": 11, fill: "var(--muted)" }, monthName(r.month)),
      i === 0 || jan ? svg("text", { x: cx, y: base + 27, "text-anchor": "middle", "font-size": 11, fill: "var(--muted)" }, r.month.slice(0, 4)) : null);
  });
  const chart = svg("svg", { class: "pused__chart", viewBox: `0 0 ${W} ${H}`, width: "100%", role: "img", "aria-labelledby": capId, focusable: "false" }, ...bars,
    svg("line", { x1: 0, y1: base, x2: W, y2: base, stroke: "var(--border-strong)", "stroke-width": 1 }));
  const caption = h("figcaption", { id: capId, class: "muted" }, [t("analytics_chart_label") + ".", top ? t("printer_used_bars_most", { month: monthName(most.month, true), amount: gramsWords(top) }) : ""].filter(Boolean).join(" "));
  return { chart, caption };
}

// "in no total" after the note: the Hub says that the printer reported this print more than once, or may have.
function usageNote(e) {
  const said = usageSaid(e);
  return e.why === "print_repeated" && e.error && e.error !== "deduction_uncertain" ? [said, t("printer_usage_note_not_counted")].filter(Boolean).join(" · ") : said;
}

// A Klipper job the Hub has no amount for: Moonraker takes usage off by itself, and may not have (its own restart).
function amountUnknown(e) {
  return String(e.id).startsWith("k-") && e.grams == null && e.spool_id != null && !e.error && !e.observe && !e.undone;
}
function usageSaid(e) {
  if (e.undone) return t("printer_usage_note_undone");
  if (e.error === "settlement_interrupted") return t("printer_usage_note_interrupted");
  if (e.error === "settlement_failed") return t("printer_usage_note_failed");
  if (e.error === "settlement_unsaved") return t("printer_usage_note_unsaved");
  if (e.error === "deduction_uncertain" && e.why === "other_spool") return t("printer_usage_note_other_spool");
  if (e.error === "deduction_uncertain" && e.why === "print_repeated") return t("printer_usage_note_print_repeated");
  if (e.error === "deduction_uncertain") return t(e.attempt == null ? "printer_usage_note_waiting" : "printer_usage_note_uncertain");
  if (e.observe) return t("printer_usage_note_logged");
  if (amountUnknown(e)) return t("printer_usage_note_amount_unknown", { id: e.spool_id });
  if (e.spool_id == null && !e.error) return t("printer_usage_note_no_spool");
  if (e.error) { const k = "printer_usage_reason_" + e.error; return t("printer_usage_note_not_taken", { reason: SW.t(k) !== k ? t(k) : String(e.error).replace(/_/g, " ") }); }
  return "";
}

function usageRow(ctx, g, e) {
  const line = resultLine(), said = g.undone.get(e.id);
  if (said) SW.result(line, "ok", said);
  const gone = /_changed$/.test(e.error || ""), from = gone || amountUnknown(e) ? "" : e.spool ? t("printer_used_from_spool", { id: e.spool.id, name: spoolTitle(e.spool) }) : e.spool === null && e.spool_id != null ? t("printer_used_spool_gone") : "";
  const note = usageNote(e);
  const sub = [from, note].filter(Boolean).join(" · ");
  const counted = !e.undone && !e.observe && e.spool_id != null && !e.error && !String(e.id).startsWith("k-");
  const b = counted ? needsHub(SW.btn(t("common_undo"), { action: "undo", name: t("printer_used_undo_name", { grams: e.grams ?? "?", job: e.job || t("printer_used_job_default") }), run: () => undoUsage(ctx, e, b) })) : null;
  return h("li", { class: "pused__row", "data-state": e.undone ? "undone" : undefined },
    h("span", { class: "pused__grams mono" }, amountUnknown(e) ? "–" : t("common_grams", { grams: e.grams ?? "?" })),
    h("span", { class: "pused__what" }, [e.job || t("printer_used_job_default"), e.slot].filter(Boolean).join(" · "), e.undone ? " " + t("recent_revision_undone") : ""),
    h("span", { class: "pused__when mono muted" }, stamp(e.at)), sub ? h("span", { class: "pused__from muted" }, sub) : null, b,
    e.attempt == null || e.undone ? null : h("div", { class: "pused__settle" }, settleButton(ctx, e, true), settleButton(ctx, e, false)), line);
}

// "Taken off" / "Not taken off": the owner's word on a deduction the Hub cannot judge.
function settleButton(ctx, e, taken) {
  const word = t(taken ? "printer_usage_settle_taken" : "printer_usage_settle_not_taken");
  const b = needsHub(SW.btn(word, { action: taken ? "settle-taken" : "settle-not-taken", run: () => settleUsage(ctx, e, taken, b),
    name: t("printer_usage_settle_name", { answer: word, grams: e.grams ?? "?", job: e.job || t("printer_used_job_default") }) }));
  return b;
}

async function settleUsage(ctx, e, taken, button) {
  const g = ctx.getPage(), words = { grams: e.grams ?? "?", id: e.spool_id ?? "?", job: e.job || "?", slot: e.slot || "?", time: stamp(e.at) };
  const r = await sheetAsk({ kind: "confirm", title: t("printer_usage_settle_title"), cancel: t("common_cancel"), opener: button,
    confirm: t(taken ? "printer_usage_settle_taken_confirm" : "printer_usage_settle_not_taken_confirm"),
    text: t(taken ? "printer_usage_settle_taken_body" : "printer_usage_settle_not_taken_body", words),
    run: () => pj(`${enc(g.id)}/usage/${enc(e.id)}/settle`, { taken_off: taken, attempt: e.attempt }) });
  if (ctx.getPage() !== g) return;
  if (r && r.entry) {
    if (r.entry.error) SW.toast(usageNote(r.entry), "warn");
    else { const text = t(taken ? "printer_usage_settled_taken" : "printer_usage_settled_now", words); g.undone.set(e.id, text); SW.toast(text); }
  }
  loadUsage(ctx);                       // also after a refusal: another page may have answered
}

async function undoUsage(ctx, e, button) {
  const g = ctx.getPage();
  const back = await sheetAsk({ kind: "confirm", title: t("printer_usage_undo_title"), cancel: t("common_keep"), confirm: t("printer_usage_undo_confirm"), opener: button,
    text: t("printer_usage_undo_body", { grams: e.grams ?? "?", job: e.job || "?", slot: e.slot || "?", time: stamp(e.at) }),
    run: () => pj(`${enc(g.id)}/usage/${enc(e.id)}/undo`, {}) });
  if (!back || ctx.getPage() !== g) return;
  const text = t("printer_used_put_back", { grams: e.grams ?? "?" });
  g.undone.set(e.id, text);
  SW.toast(text);
  loadUsage(ctx);
}

function renderMonthlyUsage(g, bar, months) {
  if (!months.length) return [bar, h("p", { class: "muted" }, t("printer_used_month_none"))];
  const th = (k) => h("th", { scope: "col" }, t("printer_used_col_" + k));
  const tableId = SW.uid("pm"), bars = SW.phone() ? null : monthBars(g, months, SW.uid("pc"));
  const table = h("table", { class: "pused__months", id: tableId }, h("thead", {}, h("tr", {}, th("month"), th("grams"), th("prints"), th("unfinished"), th("material"))),
    h("tbody", {}, months.map((m) => h("tr", {}, h("td", {}, m.month), h("td", { class: "mono" }, t("common_grams", { grams: m.grams ?? "?" })), h("td", {}, m.prints ?? ""),
      h("td", {}, m.unfinished_prints ?? ""), h("td", {}, m.top_material || "")))));
  if (!bars) return [bar, table];
  const word = (open) => (open ? t("printer_used_hide_table") : t("analytics_show_table"));
  const showTable = SW.btn(word(g.tableOpen !== false), { cls: "btn--ghost", action: "usage-table", run: () => {
    g.tableOpen = g.tableOpen === false;
    table.hidden = !g.tableOpen;
    showTable.textContent = word(g.tableOpen);
    showTable.setAttribute("aria-expanded", String(g.tableOpen));
  } });
  showTable.setAttribute("aria-expanded", String(g.tableOpen !== false));
  showTable.setAttribute("aria-controls", tableId);
  table.hidden = g.tableOpen === false;
  return [bar, h("figure", { class: "pused__figure" }, bars.chart, bars.caption, showTable), table];
}

export async function loadUsage(ctx) {
  const g = ctx.getPage();
  if (!g) return;
  await fill(g.usageBox, t("printer_group_used"), async () => {
    const bar = h("div", { class: "pused__bar" }, SW.btn(g.byMonth ? t("printer_used_last_days") : t("printer_used_by_month"), { cls: "btn--ghost", action: "usage-by-month", run: () => { g.byMonth = !g.byMonth; loadUsage(ctx); } }),
      usageMenu(g));
    if (g.days) g.days.hidden = !!g.byMonth;
    if (g.byMonth) {
      const r = await pj(`${enc(g.id)}/usage?by=month`);
      if (ctx.getPage() !== g) return null;
      return renderMonthlyUsage(g, bar, r.months || []);
    }
    const r = await pj(`${enc(g.id)}/usage?days=7`);
    if (ctx.getPage() !== g) return null;
    const list = [...(r.entries || [])].sort((a, b) => (b.attempt != null) - (a.attempt != null) || String(b.at || "").localeCompare(String(a.at || ""))).slice(0, 20);
    return [bar, list.length ? h("ul", { class: "pused" }, list.map((e) => usageRow(ctx, g, e))) : h("p", { class: "muted" }, t("printer_used_empty"))];
  }, { quiet: g.usageBox.childElementCount > 0 });
}
