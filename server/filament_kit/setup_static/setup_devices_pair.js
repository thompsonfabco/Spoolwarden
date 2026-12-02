// Device pairing dialog and station-here pairing job.
import { h, api, S, boxFor } from "./setup_core.js";
import { fill } from "./setup_regions.js";
import { change } from "./setup_form_kit.js";
import { startJob } from "./setup_tabs.js";
import { devCodeBlock, devQr, devParts, devGroup } from "./setup_devices_ui.js";

const SW = globalThis.SW;
const DEVICES = "devices";
const PAIR_EVERY = 3000;
let devPairing = false;
let devClose = null;
let refreshHook = async () => {};
let pageTitleGetter = () => null;

export function registerPairHooks({ refresh, pageTitle }) {
  if (refresh) refreshHook = refresh;
  if (pageTitle) pageTitleGetter = pageTitle;
}

document.addEventListener("sw:lock", () => {
  if (SW.lock.state !== "locked") return;
  if (devClose) devClose();
  SW.result(boxFor("readers"), null);
});

const PAIR_KINDS = {
  phone: { heading: "devices_pair_phone", text: "devices_pair_instruction_phone", print: "devices_pair_fingerprint_phone", back: "pair-phone" },
  pc: { heading: "devices_link_sync", text: "devices_pair_instruction_sync", print: "devices_pair_fingerprint_other", back: "link-sync" },
  station: { heading: "devices_link_station", text: "devices_pair_instruction_station", print: "devices_pair_fingerprint_other", back: "pair-more" },
  "home-assistant": { heading: "devices_link_home_assistant", text: "devices_pair_instruction_home_assistant", print: "devices_pair_fingerprint_other", back: "pair-more" },
};

export const devPairHere = () => startJob(boxFor("pair"), "station_pair");

export async function devPair(kind) {
  if (devPairing) return;
  devPairing = true;
  try {
    const box = boxFor("pair"), known = new Set(S.devices.map((d) => d.id));
    const r = await change(box, "pair", { kind }, () => fill(box));
    if (r) devPairDialog(kind, r, known);
  } finally { devPairing = false; }
}

function paintWaitingBody(kind, K, st, leftMs) {
  const r = st.r, urls = [];
  const text = SW.t(K.text), command = text.split("`")[1];
  const link = devCodeBlock(SW.t("devices_pair_link"), r.link);
  const main = kind === "phone"
    ? (r.qr_svg ? [h("div", { class: "pairing__qr" }, devQr(r.qr_svg, SW.t("qr_alt_pair"), urls))]
      : [h("p", { class: "muted", textContent: SW.t("qr_unavailable") }), link])
    : kind === "station" ? [devCodeBlock(SW.t("devices_pair_command"), command), link] : [link];
  st.qr = urls[0] || null;
  const minutes = Math.max(1, Math.ceil(leftMs / 60000));
  const bar = SW.progress({ name: SW.t("qr_expires", { minutes }), value: leftMs / st.total, valuetext: SW.t("qr_expires", { minutes }) });
  const expiry = h("p", { class: "muted", textContent: SW.t("qr_expires", { minutes }) });
  const nodes = [h("p", {}, ...devParts(text)), ...main,
    h("div", { class: "pairing__code" }, h("p", { class: "muted", textContent: SW.t("devices_pair_code") }),
      h("p", { class: "pairing__digits mono", textContent: devGroup(r.code) })),
    h("div", {}, h("p", { class: "muted", textContent: SW.t(K.print) }), h("p", { class: "pairing__print mono", textContent: r.fingerprint })),
    h("div", {}, bar, expiry),
    h("p", { class: "pairing__wait" }, SW.spinner(), SW.t("devices_pair_waiting"))];
  return { nodes, bar, expiry };
}

function createPairTimers(st, paint, refreshBox) {
  const left = () => Math.max(0, st.end - Date.now());
  const readState = async () => { try { return await api("state"); } catch { return null; } };
  const newcomer = (s) => (s ? s.devices.find((d) => !st.known.has(d.id)) : null);
  const stopTimers = () => { clearTimeout(st.poll); clearInterval(st.tick); };
  async function paired(fresh) {
    st.phase = "paired";
    st.name = fresh.name;
    stopTimers();
    await refreshHook(refreshBox);
    if (!st.stopped) paint();
  }
  async function expire() {
    if (st.phase !== "waiting") return;
    st.phase = "checking";
    stopTimers();
    const fresh = newcomer(await readState());
    if (st.stopped) return;
    if (fresh) { await paired(fresh); return; }
    st.phase = "expired";
    paint();
  }
  async function poll() {
    if (st.stopped || st.phase !== "waiting") return;
    const fresh = newcomer(await readState());
    if (st.stopped || st.phase !== "waiting") return;
    if (fresh) { await paired(fresh); return; }
    st.poll = setTimeout(poll, PAIR_EVERY);
  }
  return { left, stopTimers, expire, poll };
}

export function devPairDialog(kind, first, known) {
  const K = PAIR_KINDS[kind], id = SW.uid("pair"), box = boxFor("pair");
  const st = { r: first, known, phase: "waiting", end: 0, total: 1, poll: 0, tick: 0, qr: null, stopped: false, said: false, asking: false, name: "" };
  const body = h("div", { class: "pairing" }), res = h("p", { class: "result result--block dialog__result", role: "status" });
  const foot = h("div", { class: "dialog__foot" });
  const form = h("form", { class: "dialog__form", method: "dialog", novalidate: true },
    h("div", { class: "dialog__head" }, h("h2", { class: "dialog__title", id: id + "-title", textContent: SW.t(K.heading) }),
      SW.iconBtn("close", SW.t("common_close"), { action: "cancel", run: () => dlg.close() })),
    h("div", { class: "dialog__body" }, body, res), foot);
  const dlg = h("dialog", { class: "dialog dialog--wide", "aria-labelledby": id + "-title" }, form);
  let bar = null, expiry = null;
  const timers = createPairTimers(st, paint, box);

  function paint() {
    if (st.qr) { URL.revokeObjectURL(st.qr); st.qr = null; }
    SW.result(res, null);
    bar = expiry = null;
    const cancel = SW.btn(SW.t("common_cancel"), { action: "cancel", run: () => dlg.close() });
    if (st.phase === "paired") {
      const done = SW.btn(SW.t("devices_pair_done_button"), { cls: "btn--primary", action: "done", run: () => dlg.close() });
      body.replaceChildren(); SW.result(res, "ok", SW.t("qr_paired", { name: st.name })); foot.replaceChildren(done); done.focus(); return;
    }
    if (st.phase === "expired") {
      const again = SW.btn(SW.t("qr_new_code"), { cls: "btn--primary", action: "new-code", run: () => makeNew() });
      body.replaceChildren(); SW.result(res, "warn", SW.t("qr_expired")); foot.replaceChildren(cancel, again); again.focus(); return;
    }
    const built = paintWaitingBody(kind, K, st, timers.left());
    bar = built.bar; expiry = built.expiry;
    body.replaceChildren(...built.nodes);
    foot.replaceChildren(cancel);
  }
  function count() {
    if (st.phase !== "waiting") return;
    const ms = timers.left(), minutes = Math.max(1, Math.ceil(ms / 60000)), words = SW.t("qr_expires", { minutes });
    if (bar) SW.setProgress(bar, ms / st.total, words);
    if (expiry && expiry.textContent !== words) expiry.textContent = words;
    if (ms <= 60000 && !st.said) { st.said = true; SW.announce(words); }
    if (ms <= 0) timers.expire();
  }
  function begin() {
    timers.stopTimers();
    st.phase = "waiting"; st.total = Math.max(1, st.r.expires_in * 1000); st.end = Date.now() + st.total; st.said = false;
    paint();
    st.tick = setInterval(count, 1000);
    st.poll = setTimeout(timers.poll, PAIR_EVERY);
    if (st.r.expires_in <= 0) timers.expire();
  }
  async function makeNew() {
    if (st.asking) return;
    st.asking = true;
    try {
      const r = await change(res, "pair", { kind }, () => SW.result(res, null));
      if (r && !st.stopped) { st.r = r; st.known = new Set(S.devices.map((d) => d.id)); begin(); }
    } finally { st.asking = false; }
  }
  const away = () => { if (!location.hash.startsWith("#" + DEVICES)) dlg.close(); };
  globalThis.addEventListener("hashchange", away);
  devClose = () => dlg.close();
  dlg._noReturn = true;
  SW.modal(dlg, { temp: true, onClose: () => {
    st.stopped = true; devClose = null; timers.stopTimers();
    if (st.qr) URL.revokeObjectURL(st.qr);
    globalThis.removeEventListener("hashchange", away);
    if (location.hash === "#" + DEVICES + "/pair") history.replaceState(null, "", "#" + DEVICES);
    const back = document.querySelector(`.page-head__actions [data-action="${K.back}"]`);
    const titleEl = pageTitleGetter();
    if (back && back.getClientRects().length) back.focus({ preventScroll: true }); else if (titleEl) titleEl.focus({ preventScroll: true });
  } });
  begin();
  SW.openModal(dlg, document.activeElement);
  history.replaceState(null, "", "#" + DEVICES + "/pair");
  const first1 = foot.querySelector("button");
  if (first1) first1.focus();
}
