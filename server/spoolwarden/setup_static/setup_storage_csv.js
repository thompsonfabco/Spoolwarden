// CSV export and import helpers for Storage locations and Spools.
import { h, hubError, needCode, theCode, hubText, lostAnswer } from "./setup_core.js";

const SW = globalThis.SW;
const ST_STUB = {
  storage_download_csv: "Download as CSV",
  storage_csv_failed: "Could not download the file: {reason}",
  csv_import_empty: "This CSV file has no data rows.",
};
const stT = (key, vars) => {
  const v = SW.t(key, vars);
  return v !== key || !(key in ST_STUB) ? v : ST_STUB[key].replace(/\{([a-z]+)\}/g, (m, n) => (vars && vars[n] != null ? String(vars[n]) : m));
};

export async function stDownloadCsv(set, fallback) {
  const sent = SW.heldGrant();
  const r = await fetch(`/setup/api/export/${set}.csv`, { credentials: "same-origin", headers: { "X-Setup-Code": theCode() } });
  if (!r.ok) { let d = {}; try { d = await r.json(); } catch { /* not JSON */ } throw hubError(r.status, d, sent); }
  const m = /filename="([^"]+)"/.exec(r.headers.get("Content-Disposition") || "");
  const url = URL.createObjectURL(await r.blob());
  const a = h("a", { href: url, download: m ? m[1] : fallback });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

export const stCsvItem = () => ({
  label: stT("storage_download_csv"),
  icon: "download",
  action: "download-csv",
  run: () => needCode(async () => {
    try { await stDownloadCsv("locations", "locations.csv"); } catch (e) {
      if (e.locked) throw e;
      SW.toast(stT("storage_csv_failed", { reason: hubText(e.message) }), "bad");
    }
  }),
});

const CSV_SAMPLES = {
  spools: "vendor,name,material," + "colo" + "r_hex,count,net,tare,sealed,location,lot\nPolymaker,PolyTerra PLA Charcoal Black,PLA,#2B2B2E,2,1000,140,yes,,F57\nBambu Lab,PETG HF Orange,PETG,#F2762E,1,1000,,yes,Shelf B,\n",
  locations: "name,type,limit,count,prefix,fill,materials,overflow,default_overflow,sealed\nShelf A,bulk,20,,,any,,no,no,no\nBins,containers,,6,Bin ,materials,PLA;PETG,yes,no,no\n",
};

// Says that the Hub is to add this file's spools once, however often it is asked: it knows the file by its content.
// Not crypto.randomUUID: a Hub page over http has none.
function newId() {
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 15) | 64; b[8] = (b[8] & 63) | 128;
  const x = [...b].map((n) => n.toString(16).padStart(2, "0")).join("");
  return `${x.slice(0, 8)}-${x.slice(8, 12)}-${x.slice(12, 16)}-${x.slice(16, 20)}-${x.slice(20)}`;
}

async function postCsvImport(kind, dry, rawText, importId, again) {
  let d;
  await needCode(async () => {
    const ctrl = new AbortController(), sent = SW.heldGrant();
    const timer = setTimeout(() => ctrl.abort("timeout"), dry || kind !== "spools" ? 30000 : 600000);  // a large spool list takes minutes
    let r;
    try {
      r = await fetch(`/setup/api/import/${kind}?dry_run=${dry ? "1" : "0"}${importId ? `&import_id=${importId}` : ""}${again ? "&again=1" : ""}`, {
        method: "POST",
        credentials: "same-origin",
        signal: ctrl.signal,
        headers: { "Content-Type": "text/csv; charset=utf-8", "X-Setup-Code": theCode() },
        body: rawText,
      });
    } catch (err) {
      clearTimeout(timer);
      if (err && (err.name === "AbortError" || err.name === "TimeoutError") || ctrl.signal.aborted) {
        throw Object.assign(new Error(SW.t("common_timeout")), { timeout: true });
      }
      throw Object.assign(new Error(SW.t("common_hub_no_answer")), { unreachable: true });
    }
    clearTimeout(timer);
    const body = await r.json().catch(() => null);
    if (!r.ok || (!body && !dry && kind === "locations")) throw Object.assign(hubError(r.status, body || {}, sent), { unreadable: !body });
    d = body || {};
  });
  return d;
}

function renderCsvPreview(d, isSpools, table, note, commitBtn, againBtn) {
  const rows = d.rows || [];
  table.querySelector("tbody").replaceChildren(...rows.map((row) => h("tr", {},
    h("td", { textContent: String(row.n) }),
    h("td", { textContent: row.line || "" }),
    h("td", {}, row.problems && row.problems.length ? SW.status("bad", { small: true, text: row.problems.map((p) => p.text).join("; ") }) : ""))));
  table.hidden = rows.length === 0;
  const bad = rows.filter((row) => !row.ok).length;
  if (rows.length === 0) {
    note.textContent = stT("csv_import_empty");
    note.hidden = false;
  } else {
    note.textContent = [bad ? SW.t("csv_import_left_out", { count: bad }) : "", d.message ? hubText(d.message) : ""]
      .filter(Boolean).join(" ");
    note.hidden = !note.textContent;
  }
  if (isSpools) commitBtn.textContent = SW.t("csv_import_add_spools", { count: d.add || 0 });
  if (d.imported) againBtn.textContent = SW.t("csv_import_again_button", { count: d.total });
  againBtn.hidden = !d.imported;
}

// `onLost`: the answer to the import itself is lost, so nobody knows here whether it was saved.
export function stOpenCsvImport({ kind, opener, onDone, onLost }) {
  const isSpools = kind === "spools", title = SW.t(isSpools ? "csv_import_spools_title" : "csv_import_locations_title");
  let lastPreview = null, rawText = "", region = null, inFlight = false, importId = "";
  const fileField = SW.field({ label: SW.t("csv_import_file_label"), type: "file", accept: ".csv,text/csv" });
  const fileIn = fileField.querySelector(".field__control");
  const sampleLink = SW.btn(SW.t("csv_import_sample"), { cls: "btn--ghost", icon: "download", run: () => {
    const url = URL.createObjectURL(new Blob([CSV_SAMPLES[kind]], { type: "text/csv;charset=utf-8" }));
    const a = h("a", { href: url, download: `${kind}-sample.csv` });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } });
  const table = h("table", { class: "csv-import__table", hidden: true },
    h("thead", {}, h("tr", {}, h("th", { textContent: SW.t("csv_import_col_no") }),
      h("th", { textContent: SW.t(isSpools ? "csv_import_col_line" : "csv_import_col_line_locations") }),
      h("th", { textContent: SW.t("csv_import_col_problems") }))),
    h("tbody", {}));
  const note = h("p", { class: "muted", hidden: true });
  const checkBtn = SW.btn(SW.t("csv_import_check"), { disabled: true, run: () => runImport(true) });
  const commitBtn = SW.btn(SW.t(isSpools ? "csv_import_add_spools" : "csv_import_commit_locations", { count: 0 }),
    { cls: "btn--primary", disabled: true, run: () => runImport(false) });
  // the named way to add a file a second time: only a preview that says it was imported before shows it
  const againBtn = SW.btn("", { run: () => runImport(false, true) });
  againBtn.hidden = true;
  againBtn.dataset.action = "import-again";
  const cancelBtn = SW.btn(SW.t("common_cancel"), { cls: "btn--ghost", run: () => SW.closeDetail(region) });
  const canCommit = (d, bad) => (d ? (isSpools ? d.add > 0 : ((d.add || 0) + (d.change || 0) > 0) && bad === 0) : false);
  const showPreview = async () => {
    const d = await postCsvImport(kind, true, rawText, importId);
    if (!d) return;
    lastPreview = d;
    renderCsvPreview(d, isSpools, table, note, commitBtn, againBtn);
  };
  async function runImport(dry, again) {
    if (!rawText || inFlight) return;
    inFlight = true;
    const activeBtn = dry ? checkBtn : again ? againBtn : commitBtn;
    SW.fieldError(fileField, ""); SW.busy(activeBtn, SW.t("common_working"));
    checkBtn.disabled = true; commitBtn.disabled = true; againBtn.disabled = true;
    try {
      if (dry) { await showPreview(); return; }
      const d = await postCsvImport(kind, false, rawText, importId, again);
      if (!d) return;
      SW.closeDetail(region);
      SW.toast(isSpools ? [SW.t("csv_import_added_spools", { count: d.add || 0 }), d.message ? hubText(d.message) : ""]
        .filter(Boolean).join(" ")
        : SW.t("csv_import_imported_locations", { add: d.add || 0, change: d.change || 0 }), "ok");
      if (onDone) await onDone(d);
    } catch (e) {
      if (e.locked) throw e;
      if (!dry && onLost && lostAnswer(e)) { SW.closeDetail(region); onLost(); return; }
      if (!dry && importId) {
        try { await showPreview(); } catch { lastPreview = null; againBtn.hidden = true; }  // the preview says what is there
      }
      SW.fieldError(fileField, !dry && importId && lostAnswer(e) ? SW.t("csv_import_lost") : hubText(e.message));
    } finally {
      inFlight = false; SW.idle(activeBtn); checkBtn.disabled = !rawText;
      const badCount = lastPreview ? (lastPreview.rows || []).filter((row) => !row.ok).length : 0;
      commitBtn.disabled = !canCommit(lastPreview, badCount);
      againBtn.disabled = false;
    }
  }
  fileIn.addEventListener("change", async () => {
    const f = fileIn.files && fileIn.files[0];
    lastPreview = null; rawText = ""; table.hidden = true; note.hidden = true; againBtn.hidden = true;
    commitBtn.disabled = true; checkBtn.disabled = !f; SW.fieldError(fileField, "");
    if (!f) return;
    if (f.size > 5 * 1024 * 1024) { checkBtn.disabled = true; SW.fieldError(fileField, SW.t("hub_csv_too_large")); return; }
    rawText = await f.text();
    importId = isSpools ? newId() : "";
    await runImport(true);
  });
  const body = h("div", { class: "csv-import" }, fileField, sampleLink, table, note, h("div", { class: "actions" }, cancelBtn, checkBtn, againBtn, commitBtn));
  const id = `csv-import-${kind}`, prev = document.getElementById(id);
  if (prev) prev.remove();
  region = h("section", { class: "detail", id, "aria-labelledby": id + "-title", hidden: true },
    h("header", { class: "detail__head" }, SW.iconBtn("chevron", SW.t("detail_back", { name: title }), { cls: "detail__back" }),
      h("h2", { class: "detail__title group__title", id: id + "-title", tabindex: "-1", textContent: title }),
      SW.iconBtn("close", SW.t("detail_close", { name: title }), { cls: "detail__close" })),
    h("div", { class: "detail__body" }, body));
  region.addEventListener("sw:detail-close", () => region.remove());
  document.body.append(region);
  SW.openDetail(region, { opener });
}

globalThis.SW_CSV_IMPORT = stOpenCsvImport;
