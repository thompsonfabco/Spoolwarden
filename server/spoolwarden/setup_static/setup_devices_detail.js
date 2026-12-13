// Device detail dialog: facts, station status, settings form, OTA/restart, and own page.
import { h, api, needCode, coded, theCode, say, hubText, hubError } from "./setup_core.js";
import { fill } from "./setup_regions.js";
import { kvRow, isDirtyForm } from "./setup_form_kit.js";
import { devT, devKindKey, devRetry } from "./setup_devices_ui.js";

const SW = globalThis.SW;
const DEVICES = "devices";

export const devOod = (d) => (d.out_of_date && d.kind ? devT("devices_ood_" + devKindKey(d.kind), { version: d.version, newest: d.newest }) : null);
const devSay = (v) => (v == null ? SW.t("common_unknown") : typeof v === "object" ? Object.entries(v).map(([k, x]) => `${k.replace(/_/g, " ")} ${devSay(x)}`).join(" · ") : String(v));
const devLabel = (k) => { const w = String(k == null ? "" : k).replace(/_/g, " ").trim(); return w ? w[0].toUpperCase() + w.slice(1) : SW.t("common_unknown"); };

function devFacts(d) {
  const ood = devOod(d);
  return [h("dl", { class: "kv" },
    kvRow(devT("devices_detail_kind"), d.kind === "builtin" ? SW.t("devices_built_in") : d.kind ? devT("devices_kind_" + devKindKey(d.kind)) : SW.t("common_unknown")),
    kvRow(devT(d.kind === "reader" ? "devices_detail_build" : "devices_detail_version"), d.version || devT("devices_version_unknown")),
    kvRow(devT("devices_detail_paired"), d.paired || SW.t("common_unknown")),
    kvRow(devT("devices_detail_last_seen"), d.last_seen || SW.t("common_never"))),
  ood ? SW.banner({ kind: "warn", inline: true, text: ood }) : null];
}

function devReaderLine() {
  const parts = devT("devices_reader_settings", { link: "\u0001" }).split("\u0001");
  const link = h("a", { href: "#flash", textContent: SW.t("nav_flash_device") });
  link.addEventListener("click", () => { const dlg = link.closest("dialog"); if (dlg) dlg.close(); });
  return h("p", {}, parts[0], link, parts[1]);
}

function devSettingField(s) {
  const o = { row: true, label: s.label, name: s.id, attrs: { "aria-required": "false" } };
  if (s.readonly) Object.assign(o, { disabled: true, hint: s.note || null });
  if (s.kind === "switch") return SW.field({ ...o, type: "select", value: s.value ? "on" : "off", options: [{ value: "on", label: SW.t("status_on") }, { value: "off", label: SW.t("status_off") }] });
  if (s.kind === "choice") {
    const options = (s.choices || []).map((c) => (typeof c === "object" ? { value: String(c.value), label: c.label || c.text || String(c.value) } : { value: String(c), label: String(c) }));
    return SW.field({ ...o, type: "select", value: String(s.value), options });
  }
  if (s.kind === "number") {
    const lo = s.min, hi = s.max;
    const check = (v) => (/^-?\d+(\.\d+)?$/.test(v.trim()) && (lo == null || +v >= lo) && (hi == null || +v <= hi) ? null
      : lo != null && hi != null ? devT("devices_setting_number", { min: lo, max: hi }) : devT("devices_setting_number_any"));
    return SW.field({ ...o, type: "number", value: s.value, check });
  }
  if (s.kind === "text") return SW.field({ ...o, type: "text", value: s.value == null ? "" : String(s.value), placeholder: s.placeholder || undefined });
  return SW.field({ ...o, value: s.value == null ? "" : s.value });
}

const devSettingValue = (s, v) => (s.kind === "switch" ? v === "on" : s.kind === "number" ? Number(v) : String(v == null ? "" : v));

function devSettingsForm(row, list, redo) {
  const path = `device/${encodeURIComponent(row.id)}/settings`, by = new Map(list.map((s) => [s.id, s]));
  const fields = list.map(devSettingField), res = h("p", { class: "result", role: "status" });
  const save = h("button", { class: "btn btn--primary", type: "submit", textContent: devT("devices_settings_save") });
  const reset = SW.btn(devT("devices_settings_reset"), { cls: "btn--ghost", action: "reset", run: () => devResetSettings(row, redo) });
  const form = h("form", { class: "group", novalidate: true, "aria-label": devT("devices_settings_title") },
    h("div", { class: "group__body" }, ...fields), h("div", { class: "group__foot" }, res, reset, save));
  const ctl = new Map(list.map((s, i) => [s.id, fields[i]._control]));
  const shown = (id) => { const c = ctl.get(id); return c.tagName === "SELECT" ? c.selectedOptions[0].textContent : c.value; };
  const was = new Map(list.map((s) => [s.id, shown(s.id)]));
  const value = (id) => devSettingValue(by.get(id), ctl.get(id).value);
  let plan = null;
  const g = SW.formGroup(form, { title: devT("devices_settings_title"), send: async (key) => {
    if (!plan) plan = api(path, { ...Object.fromEntries(g.changed().map((k) => [k, value(k)])), code: theCode() });
    try { await plan; } catch (e) { plan = null; e.text = () => hubText(e.message); throw e; }
    was.set(key, shown(key));
    return {};
  } });
  const save0 = g.save;
  g.save = async () => {
    const keys = g.changed();
    if (keys.length) {
      const bad = fields.filter((f) => { const err = f._check && f._check(); SW.fieldError(f, err || null); return !!err; });
      if (bad.length) { bad[0]._control.focus(); return; }
      if (!(await SW.ask({ kind: "confirm", title: devT("devices_settings_preview_title"), confirm: devT("devices_settings_save"),
        body: h("ul", {}, keys.map((k) => h("li", { textContent: devT("devices_settings_change", { name: by.get(k).label, from: was.get(k), to: shown(k) }) }))) }))) return;
    }
    plan = null;
    const done = await save0();
    plan = null;
    return done;
  };
  return form;
}

function devResetSettings(row, redo) {
  return SW.ask({ kind: "confirm", title: devT("devices_settings_reset_title"), text: devT("devices_settings_reset_body"), confirm: devT("devices_settings_reset"), write: true,
    run: async (v, { result }) => {
      let r = null;
      await needCode(async () => {
        try { r = await api(`device/${encodeURIComponent(row.id)}/settings`, { reset: true, code: theCode() }); } catch (e) {
          if (e.locked) throw e;
          SW.result(result, "bad", e.message);
        }
      });
      if (!r) return false;
      redo(r.settings);
      return r;
    } });
}

function devOwnPage(d, address, pageFrom) {
  const res = h("p", { class: "result", role: "status" });
  const go = SW.btn(devT("devices_open_station"), { action: "open-station-page", run: () => coded(res, async () => {
    SW.result(res, null);
    const r = await api(`device/${encodeURIComponent(d.id)}/open`, { code: theCode() });
    if (new URL(r.address).origin !== new URL(address).origin || !r.address.startsWith(address + "#ticket=")) { say(res, SW.t("common_hub_no_answer"), false); return; }
    const a = h("a", { href: r.address, target: "_blank", rel: "noopener noreferrer" });
    document.body.append(a);
    a.click();
    a.remove();
  }) });
  return h("div", { class: "devdetail__page" }, h("p", { class: "mono", textContent: devT("devices_own_page", { address }) }),
    h("div", { class: "actions" }, go), h("p", { class: "muted", textContent: devT("devices_open_hint") }),
    pageFrom === "allowed" ? h("p", { class: "muted", textContent: devT("devices_station_allow_list_only") }) : null, res);
}

function devOtaActions(row) {
  const res = h("p", { class: "result", role: "status" });
  const id = encodeURIComponent(row.id), name = row.name || row.id;
  let busy = false;
  const runAction = async (btn, endpoint, titleKey, bodyKey, confirmKey, okKey) => {
    if (busy) return;
    const go = await SW.ask({ kind: "confirm", title: devT(titleKey, { name }), text: devT(bodyKey, { name }), confirm: devT(confirmKey), opener: btn });
    if (!go) return;
    busy = true;
    SW.busy(btn, SW.t("common_working"));
    try {
      await coded(res, async () => { SW.result(res, null); await api(`device/${id}/${endpoint}`, { code: theCode() }); say(res, devT(okKey), true); });
    } finally { busy = false; SW.idle(btn); }
  };
  const otaBtn = SW.btn(devT("devices_ota_now"), { action: "device-ota",
    run: () => runAction(otaBtn, "ota", "devices_ota_confirm_title", "devices_ota_confirm_body", "devices_ota_now", "devices_ota_queued") });
  const restartBtn = SW.btn(devT("devices_restart"), { cls: "btn--ghost", action: "device-restart",
    run: () => runAction(restartBtn, "restart", "devices_restart_confirm_title", "devices_restart_confirm_body", "devices_restart", "devices_restart_queued") });
  return h("div", { class: "devdetail__ota" }, h("div", { class: "actions" }, otaBtn, restartBtn), res);
}

function devVoiceTest(row) {
  const res = h("p", { class: "result", role: "status" });
  const btn = SW.btn(SW.t("settings_voice_test"), { action: "device-voice-test", run: async () => {
    SW.busy(btn, SW.t("common_working"));
    try {
      await coded(res, async () => {
        SW.result(res, null);
        const result = await api(`device/${encodeURIComponent(row.id)}/voice-test`, { code: theCode() });
        if (result.queued) say(res, SW.t("settings_voice_test_queued"), true);
      });
    } finally { SW.idle(btn); }
  } });
  return h("div", { class: "actions" }, btn, res);
}

async function phoneJpeg(file, limit) {
  if (!file || file.size > 20 * 1024 * 1024) throw new Error(SW.t("station_phone_photo_invalid"));
  const bitmap = await createImageBitmap(file);
  try {
    const scale = Math.min(1, 1920 / bitmap.width, 1920 / bitmap.height,
      Math.sqrt(1920 * 1080 / (bitmap.width * bitmap.height)));
    const canvas = h("canvas");
    canvas.width = Math.max(1, Math.floor(bitmap.width * scale));
    canvas.height = Math.max(1, Math.floor(bitmap.height * scale));
    const context = canvas.getContext("2d");
    context.fillStyle = "#fff";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    for (const quality of [0.85, 0.65, 0.45]) {
      const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
      if (blob && blob.size <= limit) return blob;
    }
    throw new Error(SW.t("station_phone_photo_invalid"));
  } finally { bitmap.close(); }
}

function devHandoff(row) {
  const path = `device/${encodeURIComponent(row.id)}/handoff`;
  const controls = h("div"), res = h("p", { class: "result", role: "status" });
  let snap = null, busy = false;
  const run = (work) => {
    if (busy) return;
    busy = true;
    return coded(res, async () => {
      SW.result(res, null);
      try {
        snap = await work();
        draw();
      } finally { busy = false; }
    }, () => { busy = false; });
  };
  const send = (action, extra = {}) => run(() => api(path, {
    action, flow_id: snap.flow_id, revision: snap.revision, ...extra, code: theCode(),
  }));
  const refresh = () => run(() => api(path, { action: "view", code: theCode() }));
  const button = (key, action, fn) => SW.btn(SW.t(key), { action, run: fn });
  const upload = (file) => run(async () => {
    const blob = await phoneJpeg(file, snap.max_photo_bytes);
    const response = await fetch("/setup/api/" + path + "/photo", {
      method: "POST", credentials: "same-origin", body: blob,
      signal: AbortSignal.timeout(30000),
      headers: { "Content-Type": "image/jpeg", "X-Setup-Code": theCode(),
        "X-Flow": snap.flow_id, "X-Revision": String(snap.revision) },
    });
    const result = await response.json();
    if (!response.ok) throw hubError(response.status, result);
    return result;
  });
  function draw() {
    if (!snap) {
      controls.replaceChildren(button("station_phone_continue", "station-handoff-open", refresh));
      return;
    }
    if (snap.stage === "resumed" || snap.stage === "cancelled") {
      controls.replaceChildren(h("p", { textContent: SW.t(snap.stage === "resumed" ? "station_phone_resumed" : "station_phone_cancelled") }));
      return;
    }
    const kids = [h("h3", { textContent: snap.title }), h("p", { textContent: snap.details || snap.message || "" })];
    if (snap.details && snap.message) kids.push(h("p", { textContent: snap.message }));
    if (snap.stage === "camera") {
      kids.push(h("p", { textContent: SW.t("station_phone_photo_count", { count: snap.photo_count, max: snap.max_photos }) }));
      if (snap.photo_count < snap.max_photos) {
        const file = SW.field({ type: "file", accept: "image/*", label: SW.t("station_phone_photo"),
          attrs: { capture: "environment" } });
        const add = button("station_phone_photo", "station-handoff-photo", () => upload(file._control.files[0]));
        kids.push(file, add);
      }
      if (snap.photo_count) kids.push(h("div", { class: "actions" },
        button("station_phone_remove", "station-handoff-remove", () => send("remove_last")),
        button("station_phone_recognize", "station-handoff-recognize", () => send("recognize"))));
    } else if (snap.stage === "review") {
      const field = SW.field({ type: "select", label: SW.t("station_phone_field"), value: "name",
        options: ["name", "vendor", "material", "tare"].map((key) => ({ value: key, label: SW.t("station_phone_" + key) })) });
      const value = SW.field({ type: "text", label: SW.t("station_phone_value"), value: String(snap.item.name ?? "") });
      field._control.addEventListener("change", () => { value._control.value = String(snap.item[field._control.value] ?? ""); });
      kids.push(field, value, h("div", { class: "actions" },
        button("station_phone_correct", "station-handoff-correct", () => send("correct", { field: field._control.value, value: value._control.value })),
        button("station_phone_retake", "station-handoff-retake", () => send("retake"))));
    }
    const actions = [button("station_phone_refresh", "station-handoff-refresh", refresh)];
    if (snap.stage !== "recognizing") actions.push(button("station_phone_resume", "station-handoff-resume", () => send("resume")));
    actions.push(button("common_cancel", "station-handoff-cancel", () => send("cancel")));
    kids.push(h("div", { class: "actions" }, ...actions));
    controls.replaceChildren(...kids);
  }
  draw();
  return h("div", { class: "group" }, controls, res);
}

const devAddress = (d) => "#" + DEVICES + "/" + encodeURIComponent(d.id);

export function devByAddress(list) {
  const m = location.hash.match(/^#devices\/([^/]+)$/), id = m && decodeURIComponent(m[1]);
  const d = id && id !== "pair" ? list.find((x) => x.id === id) : null;
  if (d && !document.querySelector("dialog[open]")) devDetail(d);
}

function buildDetailKids(d, r, id) {
  const row = { ...d, ...r.device };
  const kids = [...devFacts(row)];
  if (row.kind === "reader") kids.push(devReaderLine());
  if (r.ota_capable || row.ota_capable) kids.push(devOtaActions(row));
  if (r.voice_test_available) kids.push(devVoiceTest(row));
  if (r.handoff_available) kids.push(devHandoff(row));
  if (row.page && !r.status && !r.settings) kids.push(SW.banner({ kind: "warn", inline: true, text: devT("devices_down") }));
  if (r.own_page) kids.push(devOwnPage(row, r.own_page, r.page_from));
  if (r.photo) {
    const img = h("img", { class: "qr", alt: devT("devices_photo_alt"), src: `/setup/api/device/${id}/photo?t=${Date.now()}` });
    img.addEventListener("error", () => img.remove());
    kids.push(img);
  }
  const { panel: link, ...rest } = r.status || {}, how = link === "usb" || link === "wifi" ? link : null;
  const status = how ? rest : r.status;
  if (how) kids.push(h("p", { class: "devdetail__panel", textContent: devT("devices_panel_" + how) }));
  if (r.status) kids.push(h("h3", { class: "detail__heading", textContent: devT("devices_status_title") }),
    h("dl", { class: "kv" }, Object.entries(status).map(([k, v]) => kvRow(devLabel(k), devSay(v)))));
  if (r.settings) {
    const slot = h("div");
    const draw = (list) => slot.replaceChildren(devSettingsForm(row, list, draw));
    draw(r.settings);
    kids.push(h("h3", { class: "detail__heading", textContent: devT("devices_settings_title") }), slot);
    if (r.settings_dropped) kids.push(SW.banner({ kind: "warn", inline: true, text: devT("devices_settings_dropped") }));
  }
  return kids;
}

export function devDetail(d) {
  const body = h("div", { class: "devdetail" }), id = encodeURIComponent(d.id);
  history.replaceState(null, "", devAddress(d));
  SW.ask({ kind: "info", title: d.name, body, confirm: SW.t("common_close"), wide: true,
    open: (dlg, opener) => {
      SW.openModal(dlg, opener);
      dlg.addEventListener("cancel", (e) => {
        if (isDirtyForm(body)) {
          e.preventDefault();
          SW.leaveAsk(devT("devices_settings_title")).then((leave) => { if (leave) dlg.close(); });
        }
      });
    },
    run: async () => (!isDirtyForm(body) ? true : await SW.leaveAsk(devT("devices_settings_title"))),
  }).then(() => { if (location.hash === devAddress(d)) history.replaceState(null, "", "#" + DEVICES); });
  const read = () => {
    const L = SW.loading(body, { thing: d.name, items: 2, onTry: devRetry(() => read()), title: devT("devices_detail_error", { reason: "" }).trim() });
    return api("device/" + id).then((r) => { L.done(); fill(body, ...buildDetailKids(d, r, id)); }, (e) => {
      L.done();
      if (e.locked) throw e;
      fill(body, SW.errorState({ title: devT("devices_detail_error", { reason: "" }).trim(), text: hubText(e.message), level: 3, onTry: devRetry(() => read()) }));
    });
  };
  return read();
}
