// Spoolwarden shared components, the lock addition (the design, components 3.1, 3.2):
// Hub page (the web app has no lock). Exports lockChip/unlock and sets globalThis.SW_LOCK;
// the lock's state, setLock() and guard() stay in components-core.js.
import { LOCK_STATES } from "./constants.js";
import { api, ask, check, field, fieldError, guard, h, icon, lock, setLock, setting, t, toast } from "./components.js";

const AH = { "aria-hidden": "true" };

function paintLock(chip, loading) {
  const [ic, word, hint, name] = LOCK_STATES[lock.state];
  chip.dataset.state = lock.state;
  chip.hidden = lock.off;
  chip.setAttribute("aria-label", t(name));
  chip.replaceChildren(icon(ic, "icon--s"), h("span", { class: "chip__word" }, t(word)), loading
    ? h("span", { class: "chip__hint skeleton__line", ...AH }) : h("span", { class: "chip__hint", ...AH, text: t(hint) }));
}

export function lockChip(o = {}) {
  const chip = h("button", { class: "chip chip--lock", type: "button", "aria-haspopup": "dialog", on: { click: () => lockOptions(chip) } });
  chip._paint = () => paintLock(chip);   // setLock() repaints every chip
  paintLock(chip, o.loading);
  return chip;
}

async function lockOptions(chip) {
  if (lock.state === "locked") return unlock(null, null, null, chip);
  if (lock.state === "unlocked") {
    if (await ask({ title: t("lock_unlocked"), text: t("lock_unlocked_body"), cancel: t("common_close"), confirm: t("lock_now"), opener: chip })) {
      setLock("locked"); toast(t("lock_toast_locked"));
    }
    return;
  }
  const ok = await ask({
    title: t("lock_trusted"),
    text: t("lock_trusted_body", { date: lock.until }),
    opener: chip,
    body: h("p", null, h("a", {
      href: "#devices/trusted",
      text: t("lock_trusted_link"),
      on: { click: (e) => { const d = e.currentTarget.closest("dialog"); if (d) d.close(); } },
    })),
    cancel: t("common_close"),
    confirm: t("lock_trusted_stop"),
    style: "",
    run: () => api(`${setting("trustPath")}/${encodeURIComponent(lock.trustId)}/revoke`, { method: "POST" }).then(() => true),
  });
  if (ok) { setLock("locked"); toast(t("lock_toast_untrusted")); }
}

// unlock(change, run, onCancel): change names the pending change ("forget Workshop X1"), null from the chip,
// true when the code is asked only to view
export function unlock(change, run, onCancel, opener) {
  const code = field({ type: "secret", name: "code", label: t("unlock_field_label"), hint: t("unlock_field_hint"),
    short: true, mono: true, attrs: { inputmode: "numeric" } });
  const trust = lock.trustOffered ? check({ label: t("unlock_trust", { count: lock.trustDays }), name: "trust" }) : null;
  return ask({
    kind: "entry",
    title: t("unlock_title"),
    opener,
    text: setting("noCode") ? t("lock_no_code") : change === true ? t("unlock_text_view")
      : change ? t("unlock_text_change", { change }) : t("unlock_text_chip"),
    fields: [code],
    after: trust,
    confirm: t(run ? "unlock_continue" : "unlock_button"),
    busy: t("common_checking"),
    run: async () => {
      const digits = code._control.value.replace(/\D/g, "");
      const no = (text) => { fieldError(code, text); code._control.focus(); return false; };
      if (!digits) return no(t("unlock_error_empty"));
      if (digits.length !== 8) return no(t("unlock_error_length", { count: digits.length }));
      try { await api(setting("checkPath"), { method: "POST", body: { code: digits }, code: false }); }
      catch (err) {
        // TIM-3: tries left after a wrong code, the time a lockout ends; else the Hub's own words
        const d = err.data || {}, at = d.retry_at && !d.tries_left ? d.retry_at.slice(11) : "";
        return no(err.unreachable ? t("unlock_error_unreachable") : d.login_required || err.error === "login_required" ? t("ent_signin_session_expired") : at ? t("unlock_error_lockout", { time: at })
          : d.tries_left != null ? t("unlock_error_tries", { count: d.tries_left }) : err.status === 403 ? t("unlock_error_wrong") : err.text(t("unlock_error_wrong")));
      }
      fieldError(code, null);
      if (trust && trust._control.checked) {
        const r = await api(setting("trustPath"), { method: "POST", body: { code: digits }, code: false });
        setLock("trusted", { trustId: r.id, until: r.until || "" });
        toast(t("unlock_toast_trusted", { count: lock.trustDays }));
      } else { setLock("unlocked", { code: digits }); toast(t("unlock_toast_unlocked")); }
      return true;
    },
  }).then((ok) => (ok ? run && guard(change, run, onCancel) : onCancel && onCancel()));
}

export const SW_LOCK = Object.freeze({ lockChip, unlock });
globalThis.SW_LOCK = SW_LOCK;
export default SW_LOCK;
