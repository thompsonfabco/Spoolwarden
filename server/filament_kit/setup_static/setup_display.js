import { SW } from "./shared/components.js";

function display() {
  const { t, h, field, btn } = SW;
  const main = document.querySelector("main");
  const code = field({ label: t("kiosk_code"), type: "secret", attrs: { autocomplete: "off", maxlength: 80 } });
  const note = h("p", { role: "status" }), facts = h("p", { class: "kv__value" });
  let session = "", timer = null;
  async function refresh() {
    clearTimeout(timer);
    if (!session) return;
    try {
      const res = await fetch("/setup/api/display/status", { credentials: "omit", cache: "no-store", headers: { "X-Display-Session": session } });
      if (!res.ok) {
        facts.textContent = "";
        if (res.status === 401 || res.status === 403) { session = ""; form.hidden = false; note.textContent = t("kiosk_expired"); return; }
        throw Error();
      }
      const data = await res.json();
      facts.textContent = t("kiosk_stock", { count: data.active_spools });
      note.textContent = new Date().toLocaleTimeString();
    } catch { facts.textContent = ""; note.textContent = t("kiosk_offline"); }
    timer = setTimeout(refresh, 30000);
  }
  const connect = async () => {
    const pairing = code._control.value.trim();
    if (!pairing) return;
    try {
      const reply = await fetch("/setup/api/display/status", { method: "POST", credentials: "omit", cache: "no-store", headers: { "X-Display-Pairing": pairing } });
      if (!reply.ok) { note.textContent = t("kiosk_expired"); return; }
      session = (await reply.json()).session;
      code._control.value = ""; form.hidden = true; await refresh();
    } catch { note.textContent = t("kiosk_offline"); }
  };
  const form = h("form", {}, code, btn(t("kiosk_connect"), { run: connect }));
  form.onsubmit = e => { e.preventDefault(); connect(); };
  main.append(h("h1", {}, t("kiosk_title")), form, facts, note, btn(t("kiosk_fullscreen"), { run: async () => {
    try { await document.documentElement.requestFullscreen(); } catch { note.textContent = t("kiosk_fullscreen_unavailable"); }
  } }));
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
}
display();
