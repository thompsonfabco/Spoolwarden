// Weigh Station voice, language, leave demo, and local Filament Catalog settings groups.
import { BASE, HUB_PAGE, SW, act, api, failed, fill, h, hubBack, hubGroup, isHubGone, needsHub, note, openHere, resultLine, says, tt } from "./app-core.js";
import { whenText } from "./app-hub.js";

const voiceAway = (e) => e instanceof SW.HubError && (!!e.unreachable || [e.data?.error, e.data?.code].includes("unreachable"));
function voiceTestText(e) {
  const words = { busy: "voice_test_busy", off: "voice_test_off", no_answer: "voice_test_no_answer" };
  const c = e instanceof SW.HubError ? [e.data?.error, e.data?.code, e.error].find((k) => words[k]) : null;
  return c ? tt(words[c]) : says(e);
}

function voiceSlider(now, home, mark, patch, label, key, lo, hi, step, show) {
  const id = SW.uid("voice"), line = resultLine(), out = h("output", { class: "voice__value mono", for: id });
  const input = mark(h("input", { class: "voice__range", type: "range", id, min: String(lo), max: String(hi), step: String(step), value: String(now[key] ?? lo), disabled: !home, "data-voice": key }));
  const paint = () => { out.textContent = show(input.value); };
  input.oninput = paint;
  input.addEventListener("change", async () => {
    const was = now[key], v = Number(input.value);
    if (isHubGone()) { input.value = String(was ?? lo); paint(); return; }
    try { await patch({ [key]: v }); SW.result(line, "ok", SW.t("common_saved")); }
    catch (e) { input.value = String(was ?? lo); paint(); failed(line, e); }
  });
  paint();
  return h("div", { class: "voice__row" }, h("label", { class: "field__label", for: id }, label), h("div", { class: "voice__slider" }, input, out), line);
}

function voiceSpeakerRow(now, home, mark, patch, lo, hi) {
  const line = resultLine();
  const f = SW.field({ type: "number", label: tt("voice_speaker"), hint: tt("voice_speaker_hint", { count: hi - lo + 1 }), value: String(now.speaker ?? lo),
    disabled: !home, attrs: { "data-voice": "speaker" } });
  mark(f._control);
  f._control.addEventListener("change", async () => {
    const was = now.speaker ?? lo, raw = f._control.value.trim(), v = Number(raw);
    if (isHubGone()) { f._control.value = String(was); return; }
    if (!/^\d+$/.test(raw) || v < lo || v > hi) { f._control.value = String(was); SW.fieldError(f, tt("voice_speaker_error", { min: lo, max: hi })); return; }
    SW.fieldError(f, null);
    try { await patch({ speaker: v }); SW.result(line, "ok", SW.t("common_saved")); }
    catch (e) { f._control.value = String(was); SW.fieldError(f, says(e)); }
  });
  return h("div", { class: "voice__row" }, f, line);
}

function buildVoiceRows(box, now, home, mark, patch) {
  const range = Array.isArray(now.speaker_range) && now.speaker_range.length === 2 ? now.speaker_range.map(Number) : null;
  const speak = SW.toggle({ label: tt("voice_speak"), checked: !!now.speech, disabled: !home,
    apply: async (on) => { await patch({ speech: on }); return SW.t("common_saved"); } });
  mark(speak._control).addEventListener("click", (e) => { if (isHubGone()) e.preventDefault(); });
  const speaker = range ? voiceSpeakerRow(now, home, mark, patch, range[0], range[1]) : null;
  const test = home ? needsHub(SW.btn(tt("voice_test"), { action: "voice-test", run: (e) => play(e.currentTarget) })) : null;
  async function play(button) {
    const body = {}, sp = speaker && speaker.querySelector("[data-voice=speaker]");
    if (sp && /^\d+$/.test(sp.value.trim())) body.speaker = Number(sp.value.trim());
    for (const k of ["speed", "volume"]) { const i = box.querySelector(`[data-voice=${k}]`); if (i) body[k] = Number(i.value); }
    if (!SW.busy(button, tt("voice_test"))) return;
    try { await api("voice/test", { body }); SW.toast(tt("voice_test_played"), "ok"); }
    catch (e) { SW.toast(voiceTestText(e), "bad"); }
    finally { SW.idle(button); }
  }
  return [speak,
    h("p", { class: "voice__name" }, tt("voice_name", { voice: now.voice || "" })), h("p", { class: "muted" }, tt(now.remote === true ? "voice_chosen_on_station" : "voice_change_on_hub")),
    speaker,
    voiceSlider(now, home, mark, patch, tt("voice_speed"), "speed", 50, 200, 10, (v) => tt("voice_speed_value", { value: v })),
    voiceSlider(now, home, mark, patch, tt("voice_volume"), "volume", 0, 100, 1, (v) => String(v)),
    test ? h("p", {}, test) : null,
    home ? null : h("p", { class: "muted" }, tt(now.public_changes === "printers" ? "public_changes_printers_only" : "public_changes_off"))];
}

export function voiceGroup(group) {
  const home = !!HUB_PAGE;
  const vs = voiceGroup.state || (voiceGroup.state = { last: null, at: 0, again: null });
  if (!vs.hooked) { vs.hooked = true; hubBack.push(() => { if (vs.again) vs.again(); }); }
  const box = hubGroup(h("div", { class: "voice" }), () => vs.at);
  const sec = group(SW.t("settings_group_voice"), box);
  sec.hidden = true;
  let now = null, waiting = false;
  const patch = async (body) => { const r = await api("voice", { method: "PATCH", body }); Object.assign(now, r); vs.last = { ...vs.last, ...r }; return r; };     // `now` stays the object the sliders hold, so a later failure goes back to the saved value
  function draw(v, awayFlag) {
    now = v;
    const can = home || v.public_changes === "on";       // at the public address the Hub says what may be changed
    const mark = (c) => (can ? needsHub(c) : c);
    box.replaceChildren(...[awayFlag && !isHubGone() ? note("warn", SW.t("shell_hub_cannot_be_reached")) : null, ...buildVoiceRows(box, now, can, mark, patch)].filter(Boolean));
    sec.hidden = false;
  }
  function away() {
    waiting = true;
    if (vs.last && vs.last.station === true && vs.last.may_change !== false) { draw(vs.last, true); return; }
    if (vs.last) return;
    box.replaceChildren(note("warn", SW.t("shell_hub_cannot_be_reached")), h("p", {}, SW.btn(SW.t("common_try_again"), { action: "try-again", run: () => read() })));
    sec.hidden = false;
  }
  async function read() {
    let v;
    try { v = await api("voice"); }
    catch (e) {
      if (voiceAway(e)) { away(); return; }
      vs.last = null; waiting = false; sec.hidden = true; box.replaceChildren(); return;
    }
    waiting = false; vs.last = v; vs.at = Date.now();
    if (!v || v.station !== true || v.may_change === false) { sec.hidden = true; box.replaceChildren(); return; }
    draw(v, false);
  }
  vs.again = () => { if (waiting && sec.isConnected) read(); };
  if (isHubGone()) away(); else read();
  return sec;
}

const LANG_KEY = "spoolwarden.language", LANG_COOKIE = "spoolwarden_lang", PUSH_LANG_KEY = "spoolwarden.push_language";
function langChoice() { try { return localStorage.getItem(LANG_KEY) || "auto"; } catch { return "auto"; } }
function setLangChoice(v) {
  try { if (v === "auto") localStorage.removeItem(LANG_KEY); else localStorage.setItem(LANG_KEY, v); } catch { /* cookie carries it */ }
  const sec = location.protocol === "https:" ? "; Secure" : "";
  if (BASE && BASE !== "/") document.cookie = `${LANG_COOKIE}=; path=${BASE}; max-age=0; SameSite=Lax${sec}`;
  document.cookie = v === "auto"
    ? `${LANG_COOKIE}=; path=/; max-age=0; SameSite=Lax${sec}`
    : `${LANG_COOKIE}=${encodeURIComponent(v)}; path=/; max-age=31536000; SameSite=Lax${sec}`;
}
async function resendPush(code) {
  try {
    const reg = await navigator.serviceWorker.getRegistration(BASE), sub = reg && await reg.pushManager.getSubscription();
    if (!sub) return false;
    // throws for a subscription the Hub does not know: only the switch subscribes a browser again
    await api("printers/push/preferences", { method: "POST", body: { subscription: sub.toJSON() } });
    await api("printers/push/subscribe", { method: "POST", body: { subscription: sub.toJSON(), lang: code } });
    return true;
  } catch { return false; }
}
async function followPushLanguage() {
  const now = document.documentElement.lang || "en";
  let was;
  try { was = localStorage.getItem(PUSH_LANG_KEY); } catch { return; }
  if (was === now || !(navigator.serviceWorker && window.PushManager)) return;
  if (await resendPush(now)) { try { localStorage.setItem(PUSH_LANG_KEY, now); } catch { /* sent at next load */ } }
}
if (langChoice() !== "auto") setLangChoice(langChoice());
followPushLanguage();

export function languageGroup(group) {
  const live = h("p", { class: "result", role: "status" });
  const sel = SW.field({ type: "select", label: tt("settings_language_title"), options: [{ value: "auto", label: tt("language_automatic") }], value: langChoice() });
  sel.querySelector(".field__label").classList.add("sr");
  const saved = h("p", { class: "muted" });
  const paint = () => { const o = sel._control.selectedOptions[0]; saved.textContent = tt("language_saved", { choice: o ? o.textContent : tt("language_automatic") }); };
  (async () => {
    try {
      const d = await api("languages"), rows = (d.languages || []).filter((l) => l && l.installed && typeof l.code === "string");
      const label = (l) => (l.reviewed === false ? `${l.name || l.code} (${tt("language_machine")})` : l.name || l.code);
      if (!rows.some((l) => l.code === "en")) rows.unshift({ code: "en", name: "English" });
      sel._control.append(...rows.map((l) => new Option(label(l), l.code)));
      sel._control.value = [...sel._control.options].some((o) => o.value === langChoice()) ? langChoice() : "auto";
    } catch (e) { /* Automatic is all there is */ }
    paint();
  })();
  paint();
  sel._control.addEventListener("change", () => { setLangChoice(sel._control.value); location.reload(); });
  return group(tt("settings_language_title"), sel, h("p", { class: "muted" }, tt("language_help")), saved, live);
}

export async function leaveDemo(opener) {
  const done = await SW.ask({ open: openHere, kind: "destructive", title: tt("demo_leave_title"), text: tt("demo_leave_text"), confirm: tt("demo_leave"), opener, run: async () => {
    try { await api("demo/leave", { body: {} }); return true; }
    catch (err) {
      if (err instanceof SW.HubError && err.status === 409 && [err.data?.error, err.data?.code].includes("not_in_demo")) return true;
      const text = says(err);
      throw Object.assign(err, { text: () => text });
    }
  } });
  if (done) location.reload();
}

const CATALOG_MATERIALS = ["PLA", "PLA+", "PETG", "ABS", "ASA", "TPU", "PC", "PA", "PA-CF", "PVA", "HIPS"];
async function loadCatalogMaterials(material) {
  try {
    const r = await api("library/local"), list = r && Array.isArray(r.materials) ? r.materials.filter((m) => typeof m === "string" && m) : [];
    if (!list.length) return;
    const sel = material._control, cur = sel.value;
    sel.replaceChildren(new Option(tt("settings_catalog_choose_material"), ""), ...list.map((m) => new Option(m, m)), new Option(tt("catalog_material_other"), "__other__"));
    sel.value = list.includes(cur) ? cur : cur === "__other__" ? "__other__" : "";
  } catch (e) { /* fixed list stays */ }
}

export function catalogGroup() {
  const res = resultLine(), listBox = h("div", { class: "catalog__list" });
  const brand = SW.field({ label: tt("catalog_brand"), name: "brand" }), name = SW.field({ label: tt("catalog_name"), name: "name" });
  const material = SW.field({ type: "select", label: tt("catalog_material"), value: "",
    options: [{ value: "", label: tt("settings_catalog_choose_material") }, ...CATALOG_MATERIALS.map((m) => ({ value: m, label: m })), { value: "__other__", label: tt("catalog_material_other") }] });
  const other = SW.field({ label: tt("catalog_material_other_text"), name: "material_other" });
  other.hidden = true;
  loadCatalogMaterials(material);
  material._control.addEventListener("change", () => { other.hidden = material._control.value !== "__other__"; if (!other.hidden) other._control.focus(); });
  const num = (label, key) => ({ key, field: SW.field({ type: "number", decimal: true, label: tt(label), optional: true, hint: "" }) });
  const nums = [num("catalog_nozzle_min", "nozzle_min"), num("catalog_nozzle_max", "nozzle_max"), num("catalog_bed_min", "bed_min"), num("catalog_bed_max", "bed_max"),
    num("catalog_density", "density"), num("catalog_max_volumetric_speed", "max_volumetric_speed")];
  const parent = SW.field({ label: tt("catalog_bambu_parent"), optional: true, hint: "" }), notes = SW.field({ type: "textarea", label: tt("catalog_notes"), optional: true, max: 2000 });
  const fields = { brand, name, material, material_other: other, bambu_parent: parent, notes, ...Object.fromEntries(nums.map((n) => [n.key, n.field])) };
  const more = h("details", { class: "disclosure" }, h("summary", {}, h("span", { textContent: tt("catalog_more") }), SW.icon("chevron", "icon--s disclosure__chevron")),
    h("div", { class: "disclosure__body" }, ...nums.map((n) => n.field), parent, notes));
  async function loadList(quiet) {
    await fill(listBox, tt("catalog_list_title"), async () => {
      const r = await api("library/local"), entries = r.entries || [];
      if (!entries.length) return h("p", { class: "muted" }, tt("catalog_none"));
      return h("ul", { class: "catalog__entries" }, ...entries.map((en) => h("li", { class: "catalog__entry" },
        h("span", {}, [en.brand, en.name, en.material].filter(Boolean).join(" · "), en.added ? " " : "", en.added ? h("span", { class: "muted" }, tt("catalog_entry_added", { date: whenText(en.added) })) : null),
        needsHub(SW.btn(tt("catalog_remove"), { cls: "btn--ghost", action: "catalog-remove", run: async (e) => {
          const done = await SW.ask({ open: openHere, kind: "destructive", title: tt("catalog_remove"), text: tt("catalog_remove_confirm", { brand: en.brand, name: en.name }),
            confirm: tt("catalog_remove"), opener: e.currentTarget, run: async () => {
              try { await api(`library/local/${encodeURIComponent(en.id)}/remove`, { body: {} }); return true; }
              catch (err) { const text = says(err); throw Object.assign(err, { text: () => text }); }
            } });
          if (done) { SW.toast(tt("catalog_removed")); loadList(true); }
        } })))));
    }, { quiet });
  }
  const add = needsHub(SW.btn(tt("catalog_add"), { cls: "btn--primary", action: "catalog-add", run: (e) => {
    Object.values(fields).forEach((f) => SW.fieldError(f, null));
    const mat = material._control.value === "__other__" ? other._control.value.trim() : material._control.value;
    const body = { brand: brand._control.value.trim(), name: name._control.value.trim(), material: mat };
    let bad = null;
    for (const [key, f, what] of [["brand", brand, "catalog_brand"], ["name", name, "catalog_name"], ["material", material._control.value === "__other__" ? other : material, "catalog_material"]]) {
      if (!body[key]) { SW.fieldError(f, tt("catalog_required", { field: tt(what) })); bad = bad || f; }
    }
    if (bad) { bad._control.focus(); return; }
    for (const n of nums) { const v = n.field._control.value.trim().replace(",", "."); if (v) body[n.key] = Number(v); }
    if (parent._control.value.trim()) body.bambu_parent = parent._control.value.trim();
    if (notes._control.value.trim()) body.notes = notes._control.value.trim();
    return act(res, SW.t("common_adding"), async () => {
      try { await api("library/local", { body }); }
      catch (err) {
        const problems = err instanceof SW.HubError && err.data && Array.isArray(err.data.problems) ? err.data.problems : [];
        for (const p of problems) { const f = (p.field === "material" && !other.hidden ? other : fields[p.field]); if (f) { if (more.contains(f)) more.open = true; SW.fieldError(f, p.text); } }
        throw err;
      }
      for (const f of [brand, name, other, parent, notes, ...nums.map((n) => n.field)]) f._control.value = "";
      material._control.value = ""; other.hidden = true; loadList(true); return tt("catalog_added");
    }, { button: e.currentTarget });
  } }));
  const see = h("details", { class: "disclosure" }, h("summary", {}, h("span", { textContent: tt("catalog_see") }), SW.icon("chevron", "icon--s disclosure__chevron")),
    h("div", { class: "disclosure__body" }, listBox));
  see.addEventListener("toggle", () => { if (see.open) loadList(); });
  return h("div", { class: "group" }, h("div", { class: "group__head" }, h("h2", { class: "group__title", textContent: tt("catalog_form_title") }), h("p", { class: "group__desc", textContent: tt("catalog_form_intro") })),
    h("div", { class: "group__body" }, brand, name, material, other, more, h("div", {}, add), res, see));
}
globalThis.catalogGroup = catalogGroup;
