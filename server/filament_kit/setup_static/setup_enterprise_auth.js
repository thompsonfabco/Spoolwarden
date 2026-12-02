// Enterprise sign-in, step-up authentication, MFA challenge, and password change.
import { h, api, S, say } from "./setup_core.js";
import { fmtDate } from "./setup_tabs.js";
import { sbox } from "./setup_settings_ui.js";

const SW = globalThis.SW;
let refreshHook = async () => {};
export function registerEntAuthHooks({ refresh }) {
  if (refresh) refreshHook = refresh;
}

export const entFmtTime = (v) => {
  if (!v) return "—";
  if (typeof v === "number") return fmtDate(v) || "—";
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? String(v) : d.toLocaleString();
};

export function entAuthErrorText(err) {
  const code = (err && err.data && (err.data.code || err.data.error)) || (err && err.message) || "";
  if (code === "ent_db_unavailable") return SW.t("ent_db_unavailable_banner");
  if (code === "admins_local_only") return SW.t("ent_auth_admins_local_only_denied");
  if (code === "step_up_unavailable") return SW.t("ent_auth_step_up_unavailable");
  return (err && err.message) || SW.t("ent_signin_failed");
}

function entReauthAtIdp(errData) {
  const provider = errData && errData.provider === "saml" ? "saml" : "oidc";
  const aal = Number(errData && errData.required_aal) || 1;
  const next = location.pathname + location.search + location.hash;
  return SW.ask({
    title: SW.t("ent_auth_step_up_title"),
    text: SW.t("ent_auth_step_up_reauth_text"),
    confirm: SW.t("ent_auth_step_up_reauth_btn"),
    run: async () => { location.assign(`/auth/${provider}/login?next=${encodeURIComponent(next)}&reauth=${aal}`); return false; },
  }).then(() => false);
}

function entSsoErrorNotice() {
  const params = new URLSearchParams(location.search || "");
  if (params.get("sso_error") !== "step_up_unavailable") return;
  params.delete("sso_error");
  const qs = params.toString();
  history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "") + location.hash);
  SW.toast(SW.t("ent_auth_step_up_sso_unavailable"), "bad");
}
document.addEventListener("DOMContentLoaded", entSsoErrorNotice);

export function entStepUpDialog(errData) {
  const opts = Array.isArray(errData && errData.options) ? errData.options : [];
  if (opts.includes("reauthenticate_at_idp")) return entReauthAtIdp(errData);
  const firstOpt = opts[0] || { id: "totp", ui: { prompt_key: "ent_auth_provider_totp_prompt" } };
  const promptKey = (firstOpt.ui && firstOpt.ui.prompt_key) || firstOpt.prompt_key || "ent_auth_provider_totp_prompt";
  const codeField = SW.field({ label: SW.t(promptKey), name: "step_up_code", mono: true });
  return SW.ask({
    title: SW.t("ent_auth_step_up_title"),
    text: SW.t("ent_auth_step_up_text"),
    fields: [codeField],
    confirm: SW.t("ent_mfa_confirm_btn"),
    run: async (_values, { result }) => {
      const val = codeField._control.value.trim();
      if (!val) return false;
      try {
        const provider = firstOpt.id || firstOpt.provider_id || "totp";
        await api("auth/step-up/verify", { provider, proof: provider === "recovery" ? { recovery_code: val } : { code: val } });
        return true;
      } catch (e) { SW.result(result, "bad", entAuthErrorText(e)); return false; }
    },
  });
}

async function postAuthJson(path, payload, extraHeaders = {}) {
  const r = await fetch("/setup/api/" + path, {
    method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", ...extraHeaders }, body: JSON.stringify(payload),
  });
  let data = {};
  try { data = await r.json(); } catch { /* not JSON */ }
  if (!r.ok || data.error) throw Object.assign(new Error(data.error || `HTTP ${r.status}`), { data, status: r.status });
  return data;
}

function buildPasswordChangeForm(box, currentPassword, mfaEnrollRequired) {
  box.replaceChildren();
  const curPw = SW.field({ label: SW.t("ent_pw_current"), name: "current_password", type: "secret", value: currentPassword || "" });
  const newPw = SW.field({ label: SW.t("ent_pw_new"), name: "new_password", type: "secret" });
  const confPw = SW.field({ label: SW.t("ent_pw_confirm"), name: "confirm_password", type: "secret" });
  const savePwBtn = SW.btn(SW.t("ent_pw_change_btn"), { cls: "btn--primary", type: "submit" });
  return h("form", { class: "ent__form", on: { submit: async (e) => {
    e.preventDefault();
    if (!curPw._control.value || !newPw._control.value) { say(box, SW.t("ent_pw_error_empty"), false); return; }
    if (newPw._control.value !== confPw._control.value) { say(box, SW.t("ent_pw_error_mismatch"), false); return; }
    SW.busy(savePwBtn, SW.t("common_working"));
    try {
      await postAuthJson("auth/change-password", { current_password: curPw._control.value, new_password: newPw._control.value });
      curPw._control.value = newPw._control.value = confPw._control.value = "";
      if (mfaEnrollRequired) { say(box, SW.t("ent_signin_mfa_required"), true); location.hash = "#enterprise"; }
      await refreshHook();
    } catch (err) { say(box, entAuthErrorText(err), false); } finally { SW.idle(savePwBtn); }
  } } }, h("p", { class: "muted" }, SW.t("ent_signin_password_change_required")), curPw, newPw, confPw, h("div", { class: "ent__actions" }, savePwBtn), box);
}

function buildMfaForm(box, pkceQuery, mfaToken, currentPassword, options, onPasswordChange) {
  box.replaceChildren();
  const opts = Array.isArray(options) ? options : [];
  const customProvider = opts.find((o) => o && o.id && o.id !== "totp" && o.id !== "recovery") || null;
  const providerSelect = opts.length > 1 ? SW.field({ label: SW.t("ent_mfa_confirm_code"), name: "factor_provider", type: "select", value: opts[0].id,
    options: opts.map((o) => ({ value: o.id, label: (o.ui && o.ui.label_key) ? SW.t(o.ui.label_key) : o.id })) }) : null;
  const codeField = SW.field({ label: SW.t("ent_mfa_confirm_code"), name: "mfa_code", mono: true });
  const verifyBtn = SW.btn(SW.t("ent_mfa_confirm_btn"), { cls: "btn--primary", type: "submit" });
  return h("form", { class: "ent__form", on: { submit: async (e) => {
    e.preventDefault();
    const raw = codeField._control.value.trim();
    if (!raw) { say(box, SW.t("ent_signin_mfa_required"), false); return; }
    SW.busy(verifyBtn, SW.t("common_working"));
    try {
      const chosen = providerSelect ? providerSelect._control.value : (customProvider ? customProvider.id : "");
      let data;
      if (chosen && chosen !== "totp" && chosen !== "recovery") {
        data = await postAuthJson("auth/factor/verify", { pending_ref: mfaToken, provider: chosen, proof: { code: raw }, ...pkceQuery }, { Accept: "application/json" });
      } else {
        const payload = { mfa_token: mfaToken, ...pkceQuery };
        if (chosen === "recovery" || !/^\d{6}$/.test(raw)) payload.recovery_code = raw; else payload.code = raw;
        data = await postAuthJson("auth/mfa/verify", payload, { Accept: "application/json" });
      }
      if (typeof data.redirect_uri === "string" && data.redirect_uri.startsWith("/auth/client-login/consent?")) { location.assign(data.redirect_uri); return; }
      if (data.must_change_password) { onPasswordChange(currentPassword, !!data.mfa_enroll_required); return; }
      await refreshHook();
    } catch (err) { say(box, entAuthErrorText(err), false); } finally { SW.idle(verifyBtn); }
  } } }, h("p", { class: "muted" }, SW.t("ent_signin_mfa_required")), providerSelect, codeField, h("div", { class: "ent__actions" }, verifyBtn), box);
}

export function enterpriseSignInCard() {
  const box = sbox(), entCfg = (S && S.enterprise) || {}, cardBody = h("div", { class: "ent__form" });
  const hash = location.hash || "", hashQueryIdx = hash.indexOf("?");
  const locParams = new URLSearchParams(location.search || ""), hashParams = hashQueryIdx >= 0 ? new URLSearchParams(hash.slice(hashQueryIdx + 1)) : new URLSearchParams();
  const readParam = (k) => locParams.get(k) || hashParams.get(k) || "";
  const pkceQuery = {};
  for (const k of ["redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type"]) { const v = readParam(k); if (v) pkceQuery[k] = v; }
  const pkceQs = new URLSearchParams(pkceQuery).toString();
  const showPasswordChange = (cp, mfa) => cardBody.replaceChildren(buildPasswordChangeForm(box, cp, mfa));
  const showMfaChallenge = (tok, cp, opts = []) => cardBody.replaceChildren(buildMfaForm(box, pkceQuery, tok, cp, opts, showPasswordChange));
  const userField = SW.field({ label: SW.t("ent_signin_username"), name: "username", mono: true, check: (v) => (v.trim() ? null : SW.t("ent_user_error_username")) });
  const passField = SW.field({ label: SW.t("ent_signin_password"), name: "password", type: "secret" });
  const ldapToggle = entCfg.ldap_sso ? SW.toggle({ label: SW.t("ent_toggle_ldap_sso"), checked: false }) : null;
  const submitBtn = SW.btn(SW.t("ent_signin_submit"), { cls: "btn--primary", type: "submit" });
  const samlBtn = entCfg.saml_sso ? SW.btn(SW.t("ent_signin_sso_saml"), { cls: "btn--ghost", run: () => location.assign("/auth/saml/login" + (pkceQs ? "?" + pkceQs : "")) }) : null;
  const oidcBtn = entCfg.oidc_sso ? SW.btn(SW.t("ent_signin_sso"), { cls: "btn--ghost", run: () => location.assign("/auth/oidc/login" + (pkceQs ? "?" + pkceQs : "")) }) : null;
  const form = h("form", { class: "ent__form", on: { submit: async (e) => {
    e.preventDefault();
    const u = userField._control.value.trim(), p = passField._control.value;
    if (!u || !p) { say(box, SW.t("ent_signin_error_empty"), false); return; }
    SW.busy(submitBtn, SW.t("common_working"));
    try {
      const payload = { username: u, password: p, ...pkceQuery };
      if (ldapToggle) payload.provider = ldapToggle._control.checked ? "ldap" : "local";
      const data = await postAuthJson("auth/login", payload);
      passField._control.value = "";
      if (typeof data.redirect_uri === "string" && data.redirect_uri.startsWith("/auth/client-login/consent?")) { location.assign(data.redirect_uri); return; }
      if (data.mfa_required && (data.mfa_token || data.pending_ref)) { showMfaChallenge(data.mfa_token || data.pending_ref, p, data.options || []); return; }
      if (data.must_change_password) { showPasswordChange(p, !!data.mfa_enroll_required); return; }
      if (data.mfa_enroll_required) { say(box, SW.t("ent_signin_mfa_required"), true); location.hash = "#enterprise"; }
      await refreshHook();
    } catch (err) { say(box, entAuthErrorText(err), false); } finally { SW.idle(submitBtn); }
  } } }, userField, passField, ldapToggle, h("div", { class: "ent__actions" }, submitBtn, samlBtn, oidcBtn), box);
  cardBody.replaceChildren(form);
  const mfaTokenFromLoc = readParam("mfa_token");
  if (mfaTokenFromLoc) showMfaChallenge(mfaTokenFromLoc, "");
  return h("section", { class: "card ent__signin" }, h("h2", {}, SW.t("ent_signin_title")),
    h("p", { class: "muted" }, SW.t("ent_signin_subtitle", { hub: (S && S.server_name) || "" })), cardBody);
}
