// Trusted computers: a browser that needs no setup code.
import { h, api, S, theCode, say, card, boxFor, lockNote, hubText } from "./setup_core.js";
import { fill } from "./setup_regions.js";
import { asking, destroy, entryField } from "./setup_form_kit.js";
import { devRow, devCell, devStamp, devTable, devHead, devActionsHead, devRetry, devWhenOpen, devMeta, setDevTrusted } from "./setup_devices_ui.js";

const SW = globalThis.SW;
let T = { enabled: false, trusted: false, id: null, name: null, expires: null, days: 90 }; // this browser's trust as the Hub last reported it
let trustKnown = false;
let renderHook = () => {};
let refreshHook = async () => {};

export function registerTrustHooks({ render, refresh }) {
  if (render) renderHook = render;
  if (refresh) refreshHook = refresh;
}

const day = (t) => {
  const d = new Date(t * 1000), p = (n) => String(n).padStart(2, "0");
  return t ? `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}` : "";
};

export async function loadTrust() {
  const asked = SW.lock.generation;
  let reply = null;
  try { reply = await api("trust"); } catch { /* handled below */ }
  if (SW.lock.generation !== asked) return loadTrust();   // the lock or the trust changed while we waited: that answer is old
  if (!reply) {
    T = { ...T, trusted: SW.lock.state === "trusted" };
    SW.setLock(SW.lock.state, { quiet: true });
    return;
  }
  T = reply;
  const now = SW.lock.state;
  SW.lock.trustOffered = !!T.enabled;
  SW.lock.trustDays = T.days;
  SW.setLock(T.trusted ? "trusted" : SW.lock.off ? "unlocked" : now === "trusted" ? "locked" : now, { trustId: T.id, until: day(T.expires), quiet: !trustKnown });
  trustKnown = true;
}

document.addEventListener("sw:lock", (e) => {
  if (trustKnown && (e.detail === "trusted") !== !!T.trusted) loadTrust().then(() => { if (S) renderHook(); });
});

export function trustGone() {
  T = { ...T, trusted: false, id: null, name: null };
  if (SW.lock.state !== "trusted") return;
  SW.setLock("locked");
  SW.toast(SW.t("lock_trust_gone"), "warn");
}

// A late trust loss of an older grant closed nothing. Ask the Hub, so the page does not go on showing a trust that is gone as well.
export async function trustDoubt() {
  const asked = SW.lock.generation;
  let now;
  try { now = await api("trust"); } catch { return; }       // not answering: the next change is checked by the Hub
  if (SW.lock.generation !== asked || SW.lock.state !== "trusted") return;
  if (!now.trusted) trustGone(); else if (now.id !== SW.lock.trustId) await loadTrust();
}

function buildTrustRows(r) {
  return r.devices.map((d) => {
    const at = boxFor("trust:" + d.id);
    return devRow(d.id, at, 5,
      devCell("title", 1, null, h("span", { class: "devices__name", textContent: d.name }),
        d.id === r.this ? [" ", h("span", { class: "muted", textContent: SW.t("devices_trusted_this_tag") })] : null),
      devCell("made", 3, SW.t("devices_trusted_col_made"), devStamp(d.created) || SW.t("common_unknown")),
      devCell("seen", 2, SW.t("devices_col_last_seen"), d.last_seen ? SW.t("devices_trusted_seen", { time: devStamp(d.last_seen),
        address: d.last_address === "loopback" ? SW.t("devices_trusted_hub_itself") : d.last_address }) : SW.t("common_never")),
      devCell("expires", 2, SW.t("devices_trusted_col_expires"), devStamp(d.expires) || SW.t("common_unknown")),
      devCell("actions", 1, null, h("div", { class: "actions" },
        SW.btn(SW.t("common_rename"), { cls: "btn--ghost", name: SW.t("devices_rename_title", { name: d.name }), action: "rename", run: async () => {
          const ok = await asking(at, `trust/${d.id}/rename`, { kind: "entry", title: SW.t("devices_rename_title", { name: d.name }), confirm: SW.t("common_rename"),
            fields: [entryField({ label: SW.t("common_field_name"), name: "name", value: d.name }, "common_error_name")] }, ([name]) => ({ name: name.trim() }));
          if (ok && d.id === T.id) { await loadTrust(); await refreshHook(at); }
        } }),
        SW.btn(SW.t("devices_trusted_revoke"), { cls: "btn--ghost", name: SW.t("devices_trusted_revoke_named", { name: d.name }), action: "revoke", run: async () => {
          if (await asking(at, `trust/${d.id}/revoke`, destroy("devices_revoke_one_title", "devices_revoke_one_body", "devices_revoke_one_confirm", { name: d.name }),
            undefined, () => say(at, SW.t("devices_trusted_revoked", { name: d.name }), true))) loadTrust();
        } }))));
  });
}

export function trustCard() {
  const box = boxFor("trust"), all = boxFor("trust:all");
  const badge = h("span", { class: "devices__badge" }), off = h("p", { class: "muted" }), explain = h("p", { class: "muted" }), mine = h("div"), note = h("div", { role: "status" });
  const list = h("div"), foot = h("div", { class: "row" });
  const unused = h("p", { class: "muted", textContent: SW.t("settings_security_require_code_unused") });
  let me = 0, loaded = false, L = null;
  const paintTop = () => {
    badge.replaceChildren(...(T.governed ? [] : [SW.status(T.enabled ? "on" : "off")]));
    explain.textContent = SW.t("devices_trusted_explain", { count: T.days });
    off.hidden = T.enabled && !T.governed;
    unused.hidden = S?.code_asked !== false;
    off.replaceChildren(...(T.governed ? [SW.t("settings_security_governed"), " ", h("a", { href: "#enterprise", textContent: SW.t("settings_security_enterprise_open") })]
      : T.enabled ? [] : [SW.t("devices_trusted_off")]));
    mine.replaceChildren(...(T.trusted ? [h("p", { textContent: SW.t("devices_trusted_this", { name: T.name }) }),
      h("div", { class: "row" }, SW.btn(SW.t("devices_trusted_stop"), { action: "stop-trusting", run: async () => {
        if (await asking(box, `trust/${T.id}/revoke`, destroy("devices_stop_trusting_title", "devices_stop_trusting_body", "devices_stop_trusting_confirm"))) {
          T = { ...T, trusted: false, id: null, name: null };
          SW.setLock(SW.lock.off ? "unlocked" : "locked");
          SW.toast(SW.t("lock_toast_untrusted"));
        }
      } }))] : []));
  };
  const failed = (e) => SW.errorState({ title: SW.t("devices_trusted_error", { reason: "" }).trim(), text: hubText(e.message), level: 3, onTry: devRetry(() => paintList(true)) });
  async function show() {
    const n = me;
    if (!loaded && !L) L = SW.loading(list, { thing: SW.t("devices_trusted_title"), items: 2, onTry: devRetry(() => paintList(true)), title: SW.t("devices_trusted_error", { reason: "" }).trim() });
    let r;
    try { r = await api("trust/list", { code: theCode() }); } catch (e) {
      if (e.locked) throw e;
      if (n !== me) return;
      if (L) { L.done(); L = null; }
      fill(list, failed(e));
      return;
    }
    if (n !== me) return;
    if (L) { L.done(); L = null; }
    loaded = true;
    setDevTrusted(r.devices.length);
    devMeta();
    fill(list, r.devices.length ? devTable("coll--trusted", SW.t("devices_trusted_title"), [devHead("title", SW.t("common_field_name")), devHead("made", SW.t("devices_trusted_col_made"), 3),
      devHead("seen", SW.t("devices_col_last_seen"), 2), devHead("expires", SW.t("devices_trusted_col_expires"), 2), devActionsHead()], buildTrustRows(r))
      : h("p", { class: "muted", textContent: SW.t("devices_trusted_empty") }));
    foot.replaceChildren(...(r.devices.length ? [h("div", {}, SW.btn(SW.t("devices_trusted_revoke_all"), { cls: "btn--danger", action: "revoke-all", run: async () => {
      if (await asking(all, "trust/revoke_all", destroy("devices_revoke_all_title", "devices_revoke_all_body", "devices_trusted_revoke_all"),
        undefined, () => say(all, SW.t("devices_trusted_all_revoked"), true))) loadTrust();
    } }), all)] : []));
  }
  function paintList(open) {
    me++; L = null; loaded = false; list.removeAttribute("aria-busy"); foot.replaceChildren(); setDevTrusted(null); devMeta();
    if (!T.enabled) { list.replaceChildren(); note.replaceChildren(); return; }
    if (!open) { list.replaceChildren(); note.replaceChildren(lockNote("common_list_locked")); return; }
    note.replaceChildren();
    return show();
  }
  const toggle = SW.toggle({ label: SW.t("devices_trusted_title"), checked: T.enabled,
    confirm: (on) => (on ? null : { ...destroy("devices_off_title", "devices_off_body", "common_turn_off") }),
    apply: async (on) => {
      try { await api("trust/enabled", { enabled: on, code: theCode() }); } catch (e) {
        if (e.status === 409) { await loadTrust(); paintTop(); if (T.governed) toggle.remove(); }      // sign-in was switched on since the card was drawn
        throw new SW.HubError({ message: e.message, locked: e.locked });
      }
      await loadTrust(); paintTop(); paintList(SW.lock.state !== "locked");
      return SW.t(on ? "devices_trusted_on_done" : "devices_trusted_off_done");
    } });
  paintTop();
  devWhenOpen(list, paintList);
  return card([SW.t("devices_trusted_title"), " ", badge], explain, off, unused, mine, box, note, list, foot, T.governed ? null : toggle);
}
