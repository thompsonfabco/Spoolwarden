// Web Serial transport, reader provisioning, and esptool-js flashing for Flash a device.
import { h, api, theCode } from "./setup_core.js";

const SW = globalThis.SW;
const FLASH_BAUD = 460800;
const ESPRESSIF_VID = 0x303a;
const nap = (ms) => new Promise((res) => setTimeout(res, ms));
const quietTerminal = { clean() {}, writeLine() {}, write() {} };
const PROGRAM_ADDRESS = 0x10000;   // where the program starts in a merged ESP32-C3 image (station/panel_flash.py)

export const FLASH_DEVICES = {
  "printer-station": { place: "tag-reader", name: "common_reader_tag_reader", steps: ["connecting", "writing", "restarting", "sending", "report"] },
  "intake-panel": { place: "display", name: "flash_device_display", steps: ["connecting", "writing", "restarting"] },
};

export const webSerialOk = () => "serial" in navigator && globalThis.isSecureContext;
export class FlashStopped extends Error {}

export function parseHello(line) {
  const p = line.trim().split(/\s+/);
  if (p.length < 2 || p[0] !== "FK-READER" || !/^[0-9]+$/.test(p[1])) return null;
  const kv = {};
  for (const x of p.slice(2)) { const i = x.indexOf("="); if (i > 0) kv[x.slice(0, i)] = x.slice(i + 1); }
  const wifi = kv.wifi || "-", server = kv.server || "-";
  if (!["ok", "fail", "-"].includes(wifi) || !["ok", "fail", "unauth", "-"].includes(server)) return null;
  return { build: Number(p[1]), configured: kv.configured === "1", wifi, server };
}

export class SerialLines {
  constructor(port) { this.port = port; this.buf = ""; this.waiters = []; this.closed = false; this.dec = new TextDecoder(); }
  async open() {
    await this.port.open({ baudRate: 115200 });
    try { await this.port.setSignals({ dataTerminalReady: false, requestToSend: false }); } catch { /* optional signals */ }
    this.reader = this.port.readable.getReader();
    this.writer = this.port.writable.getWriter();
    this.pump = this.pumpLoop();
    return this;
  }
  async pumpLoop() {
    try {
      for (;;) {
        const { value, done } = await this.reader.read();
        if (done) break;
        this.buf += this.dec.decode(value, { stream: true });
        this.wake();
      }
    } catch { /* port went away */ }
    this.closed = true;
    this.wake();
  }
  wake() { const w = this.waiters; this.waiters = []; for (const f of w) f(); }
  async line(ms) {
    const end = Date.now() + ms;
    for (;;) {
      const i = this.buf.indexOf("\n");
      if (i >= 0) { const l = this.buf.slice(0, i).replace(/\r$/, ""); this.buf = this.buf.slice(i + 1); return l; }
      const left = end - Date.now();
      if (this.closed || left <= 0) return null;
      await new Promise((res) => { const t = setTimeout(res, left); this.waiters.push(() => { clearTimeout(t); res(); }); });
    }
  }
  async write(bytes) { await this.writer.write(bytes); }
  async close() {
    try { await this.reader.cancel(); } catch { /* gone */ }
    try { await this.pump; } catch { /* ended */ }
    try { this.reader.releaseLock(); } catch { /* released */ }
    try { this.writer.releaseLock(); } catch { /* released */ }
    try { await this.port.close(); } catch { /* gone */ }
  }
}

async function openBoard(info, ms, stopCheck) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    stopCheck();
    const ports = (await navigator.serial.getPorts()).filter((p) => {
      const i = p.getInfo();
      return i.usbVendorId === info.usbVendorId && i.usbProductId === info.usbProductId;
    });
    for (const p of ports) {
      try { return await new SerialLines(p).open(); } catch { /* not back yet */ }
    }
    await nap(500);
  }
  return null;
}

async function askHello(s, ms, stopCheck, done = () => true) {
  const end = Date.now() + ms, ask = new TextEncoder().encode("FK?\n");
  while (Date.now() < end && !s.closed) {
    stopCheck();
    try { await s.write(ask); } catch { return null; }
    const l = await s.line(Math.min(1000, Math.max(1, end - Date.now())));
    const h = l == null ? null : parseHello(l);
    if (h && done(h)) return h;
    await nap(300);
  }
  return null;
}

async function sendSetLine(s, settings, stopCheck) {
  const line = new TextEncoder().encode("FK-SET " + JSON.stringify(settings) + "\n");
  for (let i = 0; i < line.length; i += 256) { await s.write(line.slice(i, i + 256)); await nap(20); }
  const end = Date.now() + 5000;
  while (Date.now() < end) {
    stopCheck();
    const l = await s.line(end - Date.now());
    if (l == null) return { ok: false, code: "answer" };
    if (l === "FK-OK") return { ok: true };
    if (l.startsWith("FK-ERR")) return { ok: false, code: "refused", reason: l.slice(6).trim() || "?" };
  }
  return { ok: false, code: "answer" };
}

async function provisionOverSerial(info, settings, step, stopCheck) {
  step("restarting");
  let s = await openBoard(info, 20000, stopCheck);
  if (!s) return { ok: false, code: "back" };
  try {
    if (!(await askHello(s, 8000, stopCheck))) return { ok: false, code: "answer" };
    step("sending");
    const sent = await sendSetLine(s, settings, stopCheck);
    if (!sent.ok) return sent;
  } catch (e) {
    if (e instanceof FlashStopped) throw e;
    return { ok: false, code: "answer" };
  } finally { await s.close(); }
  step("report");
  let failure = null;
  const done = (h) => {
    if (!h.configured) return false;
    if (h.wifi === "fail") return true;
    if (h.wifi === "ok" && h.server === "fail") failure = h;
    return h.wifi === "ok" && (h.server === "ok" || h.server === "unauth");
  };
  // Match reader_flash.setup: join, Hub retries, final request and restart allowance.
  const end = Date.now() + 75000;
  let hello = null;
  while (!hello && Date.now() < end) {
    stopCheck();
    s = await openBoard(info, end - Date.now(), stopCheck);
    if (!s) break;
    try { hello = await askHello(s, end - Date.now(), stopCheck, done); } finally { await s.close(); }
  }
  if (!hello) hello = failure;
  if (!hello) return { ok: false, code: "late" };
  if (hello.wifi !== "ok") return { ok: false, code: "wifi" };
  if (hello.server === "unauth") return { ok: false, code: "hub_refused" };
  if (hello.server === "fail") return { ok: false, code: "hub_unreachable" };
  return { ok: true };
}

function provisionText(r, ssid, base) {
  const key = { back: "flash_error_back", answer: "flash_error_answer", refused: "flash_error_refused", late: "flash_error_late",
    wifi: "flash_error_wifi", hub_refused: "flash_error_hub_refused", hub_unreachable: "flash_error_hub_unreachable" }[r.code];
  return SW.t(key, { reason: r.reason, wifi: ssid, address: base });
}

// [start, end) of the NVS data partition in a merged image's partition table (0x8000), or null.
function nvsRange(image) {
  const u32 = (o) => (image[o] | (image[o + 1] << 8) | (image[o + 2] << 16) | (image[o + 3] << 24)) >>> 0;
  for (let off = 0x8000; off + 32 <= 0x9000 && off + 32 <= image.length; off += 32) {
    if (image[off] !== 0xaa || image[off + 1] !== 0x50) break;
    if (image[off + 2] === 1 && image[off + 3] === 2) {
      const start = u32(off + 4), end = start + u32(off + 8);
      return end <= PROGRAM_ADDRESS ? [start, end] : null;
    }
  }
  return null;
}

// What to write of a merged image: the program alone at 0x10000 when the board's first 64 KiB (head) already hold this
// image's bootloader, partition table and boot data, so the NVS partition (the panel's Wi-Fi set-up) is all that would
// change, and stays; else the whole image at 0 (a blank board, another layout, older boot data, or head unread). The
// same outcome as station/panel_flash.py, decided from the bytes because the page cannot ask the panel its version.
export function flashPlan(image, head) {
  const whole = { data: image, address: 0, keepsSettings: false };
  const nvs = nvsRange(image);
  if (!nvs || !head || head.length < PROGRAM_ADDRESS || image.length <= PROGRAM_ADDRESS) return whole;
  for (let i = 0; i < PROGRAM_ADDRESS; i++) {
    if (i === nvs[0]) { i = nvs[1] - 1; continue; }
    if (image[i] !== head[i]) return whole;
  }
  return { data: image.subarray(PROGRAM_ADDRESS), address: PROGRAM_ADDRESS, keepsSettings: true };
}

async function writeFirmwareToPort(port, data, runStep, runPercent, stopCheck, onHalf, keepSettings = false) {
  const { ESPLoader, Transport } = await import("/setup/esptool.bundle.js");
  const transport = new Transport(port, false);
  try {
    const loader = new ESPLoader({ transport, baudrate: FLASH_BAUD, terminal: quietTerminal });
    await loader.main();
    let plan = flashPlan(data, null);
    if (keepSettings) {
      let head = null;
      try { head = await loader.readFlash(0, PROGRAM_ADDRESS); } catch { head = null; }   // unread: the whole image, as before
      stopCheck();
      plan = flashPlan(data, head);
    }
    runStep("writing");
    runPercent(0);
    onHalf(true);
    await loader.writeFlash({
      fileArray: [{ data: plan.data, address: plan.address }], flashMode: "keep", flashFreq: "keep", flashSize: "keep",
      eraseAll: false, compress: true,
      reportProgress: (_i, written, total) => { stopCheck(); runPercent(Math.floor((written * 100) / total)); },
    });
    onHalf(false);
    stopCheck();
    runStep("restarting");
    await loader.after("hard_reset");
  } catch (e) {
    if (e instanceof FlashStopped) throw e;
    throw Object.assign(new Error(e.message || String(e)), { writing: true });
  } finally {
    try { await transport.disconnect(); } catch { /* closed */ }
  }
}

export async function flashHere(dev, a, sent, ctx) {
  const { runStep, runPercent, stopCheck, markDone, markFailed } = ctx;
  const tag = !!a;
  let port;
  try { port = await navigator.serial.requestPort({ filters: [{ usbVendorId: ESPRESSIF_VID }] }); } catch { return { note: true, text: SW.t("flash_no_board") }; }
  const usb = port.getInfo();
  let tok = null, half = false;
  try {
    runStep("connecting");
    if (tag) tok = await api("flash/provision", { code: theCode(), name: a.name || undefined, printer: a.printer });
    stopCheck();
    const r = await fetch(`/setup/api/firmware/${dev.id}.bin`, { credentials: "same-origin" });
    if (!r.ok) throw Object.assign(new Error(`HTTP ${r.status}`), { writing: true });
    const data = new Uint8Array(await r.arrayBuffer());
    await writeFirmwareToPort(port, data, runStep, runPercent, stopCheck, (v) => { half = v; }, dev.id === "intake-panel");
    if (!tag) { markDone(); return { ok: true, text: SW.t("flash_done_display", { version: dev.version }) }; }
    const settings = { ssid: a.ssid, pass: a.pass, base: tok.base, token: tok.token, buzzer_low: a.buzzer === "older",
      root_ca: tok.root_ca, hub_ip: tok.hub_ip, printer: tok.printer, ...(tok.ota_key ? { ota_key: tok.ota_key } : {}) };
    const res = await provisionOverSerial(usb, settings, (name) => { runStep(name); if (name === "sending") sent(); }, stopCheck);
    if (!res.ok) throw Object.assign(new Error(provisionText(res, a.ssid, tok.base + (tok.hub_ip ? " (" + tok.hub_ip + ")" : ""))), { said: true });
    markDone();
    return { ok: true, text: SW.t("flash_done_reader", { wifi: a.ssid }) + " " + SW.t("flash_token_made", { id: tok.id }) };
  } catch (e) {
    let note = "";
    if (tok) {
      try { await api(`readers/${tok.id}/revoke`, { code: theCode() }); note = " " + SW.t("flash_token_removed"); } catch { note = " " + SW.t("flash_token_kept", { id: tok.id }); }
    }
    if (e instanceof FlashStopped) return { stopped: true, text: SW.t(half ? "flash_stopped_half" : "flash_stopped") + note };
    markFailed();
    const text = e.writing ? SW.t("flash_error_write", { reason: e.message }) : e.message || String(e);
    return { ok: false, text: text + note };
  }
}
