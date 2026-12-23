// The Hub page's "Flash a device" section.
import { h, api, needCode, say, boxFor, hubText } from "./setup_core.js";
import { later, fill, readRegion } from "./setup_regions.js";
import { change } from "./setup_form_kit.js";
import { followApply, jobUnit } from "./setup_tabs.js";
import { FLASH_DEVICES, FlashStopped, webSerialOk, flashHere } from "./setup_flash_serial.js";

const SW = globalThis.SW;
const nap = (ms) => new Promise((res) => setTimeout(res, ms));
let flashPick = { device: null, where: null, buzzer: "high" };
let flashRun = null;
Object.defineProperty(globalThis, "flashRun", { get: () => flashRun, set: (v) => { flashRun = v; }, configurable: true });
let flashHost = null;
let flashWatching = false;
let flashClear = () => {};
let flashSync = () => {};
let tabNowHook = () => "";

export function registerFlashHooks({ tabNow }) {
  if (tabNow) tabNowHook = tabNow;
}

const flashJobTitle = (name) => { const t = SW.t("job_title_" + name); return t === "job_title_" + name ? SW.t("job_title_other") : t; };
const newRun = (id, extra) => (flashRun = { id, at: 0, failed: -1, done: false, running: true, pct: null, stop: false, ...extra });
const stopCheck = () => { if (flashRun && flashRun.stop) throw new FlashStopped(); };

function flashStepList(dev) {
  const keys = FLASH_DEVICES[dev].steps, run = flashRun && flashRun.id === dev ? flashRun : null;
  const items = keys.map((k, i) => {
    const failed = !!run && run.failed === i, done = !!run && !failed && (run.done || i < run.at);
    const now = !!run && run.running && !failed && !done && i === run.at;
    const num = h("span", { class: "steps__num" }, done ? [SW.icon("check", "icon--s"), h("span", { class: "sr", textContent: SW.t("steps_done") })]
      : failed ? SW.shape("s-octagon") : String(i + 1));
    const bar = now && k === "writing" && run.pct != null ? run.bar = SW.progress({ label: SW.t("flash_writing_percent", { percent: run.pct }), value: run.pct / 100 }) : null;
    return h("li", { class: "steps__step", "data-state": failed ? "failed" : done ? "done" : now ? undefined : "later", "aria-current": now ? "step" : undefined },
      num, h("div", { class: "steps__body" }, h("span", { class: "steps__title", textContent: SW.t("flash_step_" + k) }), bar));
  });
  return h("ol", { class: "steps flash-steps", "aria-label": SW.t("flash_step_write") }, ...items);
}

function drawRun(dev) {
  if (!flashHost || !flashHost.isConnected) return;
  if (flashRun) flashRun.bar = null;
  flashHost.replaceChildren(flashStepList(dev || (flashRun && flashRun.id)));
}

function runPercent(p) {
  const r = flashRun;
  if (!r || r.pct === p) return;
  r.pct = p;
  if (r.bar && r.bar.isConnected) {
    SW.setProgress(r.bar, p / 100);
    const l = r.bar.querySelector(".progress__label");
    if (l) l.textContent = SW.t("flash_writing_percent", { percent: p });
  } else drawRun();
}

function runStep(name) {
  const r = flashRun, i = FLASH_DEVICES[r.id].steps.indexOf(name);
  if (r.stop) throw new FlashStopped();
  r.at = i; r.pct = null;
  drawRun();
}

const HUB_STEPS = {
  "Finding the board": "connecting", "Writing the program": "writing", "Keeping the program that is on the board": "writing",
  "Checking what was written": "sending", "Writing the settings": "sending", "Joining the Wi-Fi": "report", "Reaching the Hub": "report",
};
const hubSig = (j) => (j ? [j.name, j.running, j.exit, j.next, j.step && j.step.text].join("|") : "");

function hubJobEnds(run, r) {
  const n = FLASH_DEVICES["printer-station"].steps.length;
  if (r && r.step) {
    const at = FLASH_DEVICES["printer-station"].steps.indexOf(HUB_STEPS[r.step.text]);
    if (at >= run.at) run.at = Math.min(n - 1, at);
  }
  run.running = false;
  const down = r && !r.lost && r.station_down;     // flashed and reported; only the station did not start again
  if (r && !r.lost && (r.exit === 0 || down || r.flashed)) run.done = true; else run.failed = run.at;
  fill(boxFor("flash"));
  drawRun();
  if (down) say(boxFor("flash"), SW.t("flash_done_station_down", { unit: down }), "warn");
  else if (run.done && run.ssid) say(boxFor("flash"), SW.t("flash_done_reader", { wifi: run.ssid }), true);
  flashSync();
}

async function followHubJob() {
  if (flashWatching || (flashRun && flashRun.running && !flashRun.hub)) return;
  flashWatching = true;
  let missed = null, stood = "";      // the run that the section said gave no result, and the log that was there then
  try {
    while (tabNowHook() === "flash") {
      let r;
      try { r = await api("job?from=999999999"); } catch { await nap(2000); continue; }
      if (flashRun && flashRun.running && !flashRun.hub) return;
      if (missed && !flashRun) {
        if (r.name === "reader_setup" && r.run === missed.job) { flashRun = missed; fill(boxFor("flash")); }      // it started after all
        else if (r.running || `${r.name} ${r.run}` !== stood) return;                     // another job has started
        else { for (let i = 0; i < 10 && !flashRun && tabNowHook() === "flash"; i++) await nap(1000); continue; }
      }
      const run = flashRun && flashRun.hub ? flashRun : newRun("printer-station", { hub: true, seen: true, since: Date.now() });
      const mine = r.name === "reader_setup" && (run.job ? r.run === run.job : r.running || run.seen || hubSig(r) !== run.before);
      if (!mine) {
        // the job never ran, or a newer one has its log: the old log's end is not shown for it
        if (run.began || Date.now() - run.since > globalThis.SW_JOBS.START_WAIT_MS) {
          flashRun = null; fill(boxFor("flash")); drawRun("printer-station");
          say(boxFor("flash"), run.job ? SW.t("job_no_result", { title: SW.t("job_title_reader_setup"), unit: jobUnit("reader_setup") }) : SW.t("job_no_result_unnamed"), "warn"); flashSync();
          if (run.began || !run.job || r.running) return;
          missed = run; stood = `${r.name} ${r.run}`;
          continue;
        }
        await nap(1000); continue;
      }
      run.began = true;
      run.job = run.job || r.run;
      if (!r.running) { hubJobEnds(run, r); return; }
      run.seen = true;
      const n = FLASH_DEVICES["printer-station"].steps.length;
      if (r.step) {
        const at = FLASH_DEVICES["printer-station"].steps.indexOf(HUB_STEPS[r.step.text]);
        if (at >= run.at) run.at = Math.min(n - 1, at);
      }
      drawRun();
      await nap(1000);
    }
  } finally { flashWatching = false; }
}

function flashChoice(name, legend, options, value, onPick, legendSr) {
  const fs = SW.segmented({ legend, legendSr, name, value, wide: true, cls: "flash-choice", options });
  fs.addEventListener("change", (e) => onPick(e.target.value));
  return fs;
}

function buildFlashControls(F, devs) {
  const phone = SW.phone();
  if (!flashPick.where || (phone && flashPick.where === "computer")) flashPick.where = webSerialOk() && !phone ? "computer" : "hub";
  const boards = () => F.server_boards || [];
  const ssid = SW.field({ label: SW.t("flash_wifi_name"), name: "ssid", check: (v) => (v.trim() ? null : SW.t("flash_wifi_name_error")) });
  const pass = SW.field({ label: SW.t("flash_wifi_password"), type: "secret", name: "pass", hint: SW.t("flash_wifi_password_hint"), optional: true });
  const again = SW.field({ label: SW.t("flash_wifi_again"), type: "secret", name: "again", optional: true,
    check: (v) => (v === pass._control.value ? null : SW.t("flash_wifi_mismatch")) });
  const buzzer = flashChoice("flash-buzzer", SW.t("flash_buzzer"), [{ value: "high", label: SW.t("flash_buzzer_high") }, { value: "older", label: SW.t("flash_buzzer_older") }],
    flashPick.buzzer, (v) => { flashPick.buzzer = v; });
  const printer = SW.field({ label: SW.t("flash_printer"), type: "select", name: "printer", hint: SW.t("flash_printer_hint"),
    options: [{ value: "", label: SW.t("flash_printer_reader") }, ...(F.printers || []).map((p) => ({ value: p.id, label: p.name }))] });
  const name = SW.field({ label: SW.t("flash_name"), name: "name", optional: true, hint: SW.t("flash_name_hint") });
  const board = SW.field({ label: SW.t("flash_board"), type: "select", name: "board", options: boards().map((b) => ({ value: b.port, label: SW.t("flash_board_option", { port: b.port, product_name: b.product }) })) });
  const settingsEl = h("div", { class: "flash-form" }, ssid, pass, again, buzzer, printer, name, board);
  const answers = () => {
    const bad = [[ssid, ssid._check()], [again, again._check()]].filter(([f, e]) => (SW.fieldError(f, e), e));
    if (bad.length) { bad[0][0]._control.focus(); return null; }
    return { ssid: ssid._control.value.trim(), pass: pass._control.value, buzzer: flashPick.buzzer, printer: printer._control.value, name: name._control.value.trim() };
  };
  return { phone, boards, ssid, pass, again, buzzer, board, settingsEl, answers, devs };
}

function drawFlash(body, F, J) {
  const devs = F.devices.filter((d) => d.bundled && FLASH_DEVICES[d.id]);
  if (!devs.length) { fill(body, SW.empty({ icon: "flash", title: SW.t("flash_empty_title"), text: SW.t("flash_empty_text") })); return; }
  const place = location.hash.slice(1).split("/")[1];
  const fromAddress = devs.find((d) => FLASH_DEVICES[d.id].place === place);
  if (fromAddress) flashPick.device = fromAddress.id;
  else if (!devs.some((d) => d.id === flashPick.device)) flashPick.device = devs[0].id;
  const c = buildFlashControls(F, devs), box = boxFor("flash");
  const state = () => ({ dev: devs.find((d) => d.id === flashPick.device), here: flashPick.where === "computer" });
  const running = () => !!flashRun && flashRun.running;
  const hubBusy = () => !!(J && J.running && J.name !== "reader_setup");
  const deviceEl = flashChoice("flash-device", SW.t("flash_step_device"), devs.map((d) => ({ value: d.id, label: SW.t(FLASH_DEVICES[d.id].name),
    count: SW.t("flash_firmware", { version: d.version }) })), flashPick.device, (v) => {
    flashPick.device = v; history.replaceState(null, "", "#flash/" + FLASH_DEVICES[v].place);
    if (!running()) { flashRun = null; fill(box); }
    sync();
  }, true);
  const whereEl = SW.segmented({ legend: SW.t("flash_step_plugged"), legendSr: true, name: "flash-where", value: flashPick.where, options: [
    { value: "computer", label: SW.t("flash_plugged_computer"), disabled: c.phone }, { value: "hub", label: SW.t("flash_plugged_hub") }] });
  whereEl.addEventListener("change", (e) => { flashPick.where = e.target.value; if (!running()) { flashRun = null; fill(box); } sync(); });
  const warning = h("div");
  if (F.tag_reader_warning) say(warning, F.tag_reader_warning, "warn");
  const flashStub = { flash_refresh_boards: "Refresh boards", flash_hub_running_hint: "Flashing on the Hub runs to completion and cannot be stopped mid-write." };
  const flashT = (k) => { const v = SW.t(k); return v !== k ? v : (flashStub[k] || k); };
  const goHere = SW.btn(SW.t("flash_connect_write"), { cls: "btn--primary" }), goHub = SW.btn(SW.t("flash_write_hub"), { cls: "btn--primary" });
  const refreshBoardsBtn = SW.btn(flashT("flash_refresh_boards"), { cls: "btn--ghost", action: "refresh-boards" }), stop = SW.btn(SW.t("common_stop"));
  const hint = h("p", { class: "muted", textContent: SW.t("flash_connect_hint") }), hubRunningHint = h("p", { class: "muted", textContent: flashT("flash_hub_running_hint") });
  const displayHub = h("p", { textContent: SW.t("flash_display_hub") });
  flashHost = h("div", { class: "flash-run" });
  const writeEl = h("div", { class: "flash-write" }, displayHub, h("div", { class: "row" }, goHere, goHub, refreshBoardsBtn, stop, hint, hubRunningHint), flashHost, box);
  wireFlashButtons({ goHere, goHub, stop, state, running, c, box });
  const step = (title, ...kids) => h("li", { class: "steps__step" }, h("span", { class: "steps__num" }), h("div", { class: "steps__body" }, h("span", { class: "steps__title", textContent: title }), ...kids));
  const settingsStep = step(SW.t("flash_step_settings"), warning, c.settingsEl);
  const stepsEl = h("ol", { class: "steps" }, step(SW.t("flash_step_device"), deviceEl),
    step(SW.t("flash_step_plugged"), whereEl, c.phone ? h("p", { class: "muted", textContent: SW.t("flash_phone_note") }) : null, h("p", { class: "muted", textContent: SW.t("flash_plugged_hint") })),
    settingsStep, step(SW.t("flash_step_write"), writeEl));
  const sync = () => syncFlashUi({ state, running, hubBusy, F, J, c, deviceEl, whereEl, settingsStep, warning, goHere, goHub, refreshBoardsBtn, stop, hint, hubRunningHint, displayHub, stepsEl });
  flashSync = sync;
  flashClear = () => { c.pass._control.value = c.again._control.value = ""; };
  fill(body, h("p", { class: "muted", textContent: SW.t("flash_intro") }), stepsEl);
  sync();
  startBoardPoll(body, F, c, state, running, refreshBoardsBtn, box, sync);
  if (flashRun && flashRun.hub && flashRun.running || J && J.running && J.name === "reader_setup") followHubJob();
}

function wireFlashButtons({ goHere, goHub, stop, state, running, c, box }) {
  goHere.addEventListener("click", () => {
    const { dev, here } = state();
    if (!here || running() || goHere.getAttribute("aria-disabled") === "true") return;
    const tag = dev.id === "printer-station", a = tag ? c.answers() : null;
    if (tag && !a) return;
    needCode(async () => {
      fill(box); newRun(dev.id, { ssid: a && a.ssid }); drawRun(dev.id); flashSync();
      const r = await flashHere(dev, a, () => flashClear(), { runStep, runPercent, stopCheck, markDone: () => { flashRun.done = true; }, markFailed: () => { flashRun.failed = flashRun.at; } });
      flashRun.running = false;
      if (r.note || r.stopped) flashRun = r.stopped ? flashRun : null;
      drawRun(dev.id); say(box, r.text, r.note ? "info" : r.stopped ? "warn" : r.ok); flashSync();
    });
  });
  stop.addEventListener("click", () => { if (flashRun) flashRun.stop = true; stop.disabled = true; });
  goHub.addEventListener("click", async () => {
    if (running() || goHub.getAttribute("aria-disabled") === "true") return;
    const a = c.answers();
    if (!a) return;
    const port = c.boards().length > 1 ? c.board._control.value : c.boards()[0].port;
    const before = await api("job?from=999999999").then(hubSig, () => "");
    change(box, "flash/server", { ssid: a.ssid, pass: a.pass, buzzer: a.buzzer === "older" ? "low" : "high", port, printer: a.printer, name: a.name || undefined }, (r) => {
      newRun("printer-station", { hub: true, ssid: a.ssid, since: Date.now(), before, job: r.job_run && r.job_run.run });
      flashSync(); say(box, SW.t("flash_hub_started"), "info"); followApply(true, r); followHubJob();
    }, [c.pass._control, c.again._control]);
  });
}

function syncFlashUi({ state, running, hubBusy, F, J, c, deviceEl, whereEl, settingsStep, warning, goHere, goHub, refreshBoardsBtn, stop, hint, hubRunningHint, displayHub, stepsEl }) {
  const { dev, here } = state(), tag = dev.id === "printer-station", busy = running();
  c.settingsEl.hidden = !tag; warning.hidden = !tag || !F.tag_reader_warning; settingsStep.hidden = !tag;
  c.board.hidden = !(tag && !here && c.boards().length > 1);
  for (const i of deviceEl.elements) i.disabled = busy;
  for (const i of whereEl.elements) i.disabled = busy || (c.phone && i.value === "computer");
  for (const i of [...c.buzzer.elements, ...c.settingsEl.querySelectorAll(".field__control")]) i.disabled = busy;
  goHere.hidden = !here; goHub.hidden = here || !tag; refreshBoardsBtn.hidden = here || !tag || busy;
  stop.hidden = !(here && busy); stop.disabled = !!(flashRun && flashRun.stop);
  hint.hidden = !here || busy;
  hubRunningHint.hidden = here || !tag || !(busy || (flashRun && flashRun.hub && flashRun.running) || hubBusy());
  displayHub.hidden = here || tag; flashHost.hidden = !(here || tag);
  SW.disable(goHere, !here ? null : busy ? SW.t("common_busy_wait") : !webSerialOk() ? SW.t("flash_no_serial") : null);
  SW.disable(goHub, here || !tag ? null : busy || (flashRun && flashRun.hub && flashRun.running) ? SW.t("common_busy_wait")
    : hubBusy() ? SW.t("flash_wait_job", { title: flashJobTitle(J.name) }) : !c.boards().length ? SW.t("flash_no_boards") : null);
  let n = 0;
  for (const li of stepsEl.children) if (!li.hidden) li.querySelector(".steps__num").textContent = String(++n);
  drawRun(dev.id);
}

function startBoardPoll(body, F, c, state, running, refreshBoardsBtn, box, sync) {
  const refreshBoards = async (manual = false) => {
    if (manual) SW.busy(refreshBoardsBtn, SW.t("common_working"));
    try {
      const f = await api("firmware"), next = f.server_boards || [];
      if (JSON.stringify(next) === JSON.stringify(c.boards())) return;
      F.server_boards = next;
      const prev = c.board._control.value;
      c.board._control.replaceChildren(...next.map((b) => h("option", { value: b.port, textContent: SW.t("flash_board_option", { port: b.port, product_name: b.product }) })));
      if (next.some((b) => b.port === prev)) c.board._control.value = prev;
      sync();
    } catch (e) { if (manual) say(box, hubText(e.message), false); } finally { if (manual) SW.idle(refreshBoardsBtn); }
  };
  refreshBoardsBtn.addEventListener("click", () => refreshBoards(true));
  const poll = setInterval(async () => {
    if (!body.isConnected) { clearInterval(poll); return; }
    const { dev, here } = state();
    if (!here && dev.id === "printer-station" && !running()) await refreshBoards(false);
  }, 3000);
}

export function flashTab() {
  const body = h("div");
  later(readRegion(body, "flash", () => Promise.all([api("firmware"), api("job?from=999999999")]), ([F, J]) => drawFlash(body, F, J)));
  return [h("section", { class: "card" }, body)];
}
