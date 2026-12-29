// Enterprise sign-in, step-up authentication, MFA challenge, passkey enrolment, and password change.
import { h, api, S, say, dbAwayText } from "./setup_core.js";
import { fmtDate } from "./setup_tabs.js";
import { sbox } from "./setup_settings_ui.js";
import { destroy, entryField } from "./setup_form_kit.js";
import { webauthnSupported, isIpHostname, passkeyGet, passkeyCreate } from "./setup_enterprise_webauthn.js";

const SW = globalThis.SW; // Shared UI toolkit namespace
let refreshHook = async () => {}; // Callback to refresh the setup shell after auth state changes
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
  if (err && err.name === "NotAllowedError") return SW.t("ent_passkey_cancelled");
  const code = (err && err.data && (err.data.code || err.data.error)) || (err && err.message) || "";
  if (code === "ent_db_unavailable") {
    const busy = ["pool_exhausted", "conflict"].includes(err?.data?.reason);
    if (busy) return SW.t("ent_db_busy");
    return (err.data?.message && dbAwayText(err.data.message)) || SW.t("ent_db_unavailable_banner"); // the server's sentence names the repair command
  }
  if (code === "admins_local_only") return SW.t("ent_auth_admins_local_only_denied");
  if (code === "step_up_unavailable") return SW.t("ent_auth_step_up_unavailable");
  if (["invalid_enrol_code", "enrol_code_required", "invalid_mfa_code"].includes(code)) return SW.t("ent_" + code);
  return (err && err.message) || SW.t("ent_signin_failed");
}

function passkeyEnvProblem() {
  if (!webauthnSupported()) return "ent_passkey_unsupported";
  if (!window.isSecureContext || isIpHostname(location.hostname)) return "ent_passkey_insecure_notice";
  return "";
}

function isWebauthnOpt(opt) {
  if (!opt) return false;
  if (opt === "webauthn") return true;
  const id = opt.provider_id || opt.id;
  const inputKind = opt.input_kind || (opt.ui && opt.ui.input_kind);
  return id === "webauthn" || inputKind === "webauthn";
}

function normalizeStepUpOpt(opt) {
  if (typeof opt === "string") {
    return {
      id: opt,
      ui: {
        label_key: `ent_auth_provider_${opt}_label`,
        prompt_key: `ent_auth_provider_${opt}_prompt`,
      },
    };
  }
  return opt;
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

async function runPasskeyStepUp() {
  const beginRes = await api("auth/step-up/begin", { provider: "webauthn" });
  const chData = (beginRes && beginRes.challenge && beginRes.challenge.data) || {};
  const credential = await passkeyGet(chData.publicKey);
  await api("auth/step-up/verify", {
    provider: "webauthn",
    proof: { pending_ref: chData.pending_ref, challenge_id: chData.challenge_id, credential },
  });
  return true;
}

export function entStepUpDialog(errData) {
  const rawOpts = Array.isArray(errData && errData.options) ? errData.options : [];
  if (rawOpts.includes("reauthenticate_at_idp")) return entReauthAtIdp(errData);
  const opts = rawOpts.length ? rawOpts.map(normalizeStepUpOpt) : [{ id: "totp", ui: { prompt_key: "ent_auth_provider_totp_prompt", label_key: "ent_auth_provider_totp_label" } }];
  const firstOpt = opts[0];
  const providerSelect = opts.length > 1 ? SW.field({
    label: SW.t("ent_mfa_confirm_code"),
    name: "step_up_provider",
    type: "select",
    value: firstOpt.provider_id || firstOpt.id || "totp",
    options: opts.map((o) => {
      const pid = o.provider_id || o.id || "totp";
      const labelKey = o.label_key || (o.ui && o.ui.label_key) || "";
      const lbl = labelKey ? SW.t(labelKey) : pid;
      return { value: pid, label: lbl };
    }),
  }) : null;
  const promptKey = (firstOpt.ui && firstOpt.ui.prompt_key) || firstOpt.prompt_key || "ent_auth_provider_totp_prompt";
  const nonWebauthnOnly = opts.every((o) => !isWebauthnOpt(o));
  const webauthnOnly = opts.every((o) => isWebauthnOpt(o));
  const codeField = webauthnOnly ? null : SW.field({ label: SW.t(promptKey), name: "step_up_code", mono: true, optional: !nonWebauthnOnly });
  if (providerSelect && codeField) {
    const syncVis = () => { codeField.hidden = providerSelect._control.value === "webauthn"; };
    providerSelect._control.addEventListener("change", syncVis);
    syncVis();
  }
  const fields = [providerSelect, codeField].filter(Boolean);
  return SW.ask({
    title: SW.t("ent_auth_step_up_title"),
    text: SW.t("ent_auth_step_up_text"),
    fields,
    confirm: SW.t("ent_mfa_confirm_btn"),
    run: async (_values, { result }) => {
      const provider = providerSelect ? providerSelect._control.value : (firstOpt.id || firstOpt.provider_id || "totp");
      try {
        if (provider === "webauthn") return await runPasskeyStepUp();
        const val = codeField ? codeField._control.value.trim() : "";
        if (!val) return false;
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
  if (!r.ok || data.error) throw Object.assign(new Error(SW.unconfirmedText(data) || data.error || `HTTP ${r.status}`), { data, status: r.status });
  return data;
}

// The page the sign-in was asked for (`next`), only when it is a path on this Hub.
function signInReturn() {
  const hash = location.hash || "", at = hash.indexOf("?");
  const next = new URLSearchParams(location.search || "").get("next")
    || (at >= 0 ? new URLSearchParams(hash.slice(at + 1)).get("next") : "") || "";
  if (!next.startsWith("/") || next.startsWith("//") || /[\\\u0000-\u0020\u007f]/.test(next)) return "";
  return next;
}

// A finished sign-in goes back where it came from; without `next` the page shows itself again.
async function afterSignIn() {
  const back = signInReturn();
  if (back) location.assign(back);
  else await refreshHook();
}

async function handleSignInOutcome(data, box, { onPasswordChange, onMfaChallenge, currentPassword = "" }) {
  if (typeof data.redirect_uri === "string" && data.redirect_uri.startsWith("/auth/client-login/consent?")) {
    location.assign(data.redirect_uri);
    return;
  }
  if (data.mfa_required && (data.mfa_token || data.pending_ref) && onMfaChallenge) {
    onMfaChallenge(data.mfa_token || data.pending_ref, currentPassword, data.options || []);
    return;
  }
  if (data.must_change_password && onPasswordChange) {
    onPasswordChange(currentPassword, !!data.mfa_enroll_required);
    return;
  }
  if (data.phr_enroll_required) {
    say(box, SW.t("ent_passkey_phr_enroll_required"), true);
    location.hash = "#enterprise";
  } else if (data.mfa_enroll_required) {
    say(box, SW.t("ent_signin_mfa_required"), true);
    location.hash = "#enterprise";
  } else if (!data.mfa_required) {
    await afterSignIn();
    return;
  }
  await refreshHook();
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
      if (mfaEnrollRequired) { say(box, SW.t("ent_signin_mfa_required"), true); location.hash = "#enterprise"; await refreshHook(); }
      else await afterSignIn();
    } catch (err) { say(box, entAuthErrorText(err), false); } finally { SW.idle(savePwBtn); }
  } } }, h("p", { class: "muted" }, SW.t("ent_signin_password_change_required")), curPw, newPw, confPw, h("div", { class: "ent__actions" }, savePwBtn), box);
}

function buildMfaForm(box, pkceQuery, mfaToken, currentPassword, options, onPasswordChange) {
  box.replaceChildren();
  // a challenge entered by address (?mfa_token=) arrives without the factor list: ask for the one-time or recovery code
  const opts = Array.isArray(options) && options.length ? options : [{ provider_id: "totp" }];
  const hasWebauthn = opts.some(isWebauthnOpt);
  const nonWebauthnOpts = opts.filter((o) => !isWebauthnOpt(o));
  const customProvider = nonWebauthnOpts.find((o) => {
    const pid = o && (o.provider_id || o.id);
    return pid && pid !== "totp" && pid !== "recovery";
  }) || null;
  const providerSelect = nonWebauthnOpts.length > 1 ? SW.field({
    label: SW.t("ent_mfa_confirm_code"),
    name: "factor_provider",
    type: "select",
    value: nonWebauthnOpts[0].provider_id || nonWebauthnOpts[0].id,
    options: nonWebauthnOpts.map((o) => {
      const pid = o.provider_id || o.id;
      const labelKey = o.label_key || (o.ui && o.ui.label_key) || "";
      return { value: pid, label: labelKey ? SW.t(labelKey) : pid };
    }),
  }) : null;
  const codeField = nonWebauthnOpts.length ? SW.field({ label: SW.t("ent_mfa_confirm_code"), name: "mfa_code", mono: true }) : null;
  const verifyBtn = nonWebauthnOpts.length ? SW.btn(SW.t("ent_mfa_confirm_btn"), { cls: "btn--primary", type: "submit" }) : null;
  const envProblem = passkeyEnvProblem();
  const passkeyBtn = hasWebauthn ? SW.btn(SW.t("ent_passkey_use_btn"), {
    cls: nonWebauthnOpts.length ? "btn--ghost" : "btn--primary",
    run: async () => {
      SW.busy(passkeyBtn, SW.t("common_working"));
      try {
        const initRes = await postAuthJson("auth/factor/verify", {
          pending_ref: mfaToken, provider: "webauthn", init_only: true, ...pkceQuery,
        }, { Accept: "application/json" });
        const chData = (initRes.challenge && initRes.challenge.data) || {};
        const credential = await passkeyGet(chData.publicKey);
        const data = await postAuthJson("auth/factor/verify", {
          pending_ref: initRes.pending_ref || mfaToken,
          provider: "webauthn",
          proof: { challenge_id: chData.challenge_id, credential },
          ...pkceQuery,
        }, { Accept: "application/json" });
        await handleSignInOutcome(data, box, { onPasswordChange, currentPassword });
      } catch (err) { say(box, entAuthErrorText(err), false); } finally { SW.idle(passkeyBtn); }
    },
  }) : null;
  if (passkeyBtn && envProblem) passkeyBtn.disabled = true;
  const passkeyNotice = (hasWebauthn && envProblem) ? h("p", { class: "muted ent__passkey-note" }, SW.t(envProblem)) : null;
  return h("form", { class: "ent__form", on: { submit: async (e) => {
    e.preventDefault();
    if (!codeField || !verifyBtn) return;
    const raw = codeField._control.value.trim();
    if (!raw) { say(box, SW.t("ent_signin_mfa_required"), false); return; }
    SW.busy(verifyBtn, SW.t("common_working"));
    try {
      const chosen = providerSelect ? providerSelect._control.value : (customProvider ? (customProvider.provider_id || customProvider.id) : "");
      let data;
      if (chosen && chosen !== "totp" && chosen !== "recovery") {
        data = await postAuthJson("auth/factor/verify", { pending_ref: mfaToken, provider: chosen, proof: { code: raw }, ...pkceQuery }, { Accept: "application/json" });
      } else {
        const payload = { mfa_token: mfaToken, ...pkceQuery };
        if (chosen === "recovery" || !/^\d{6}$/.test(raw)) payload.recovery_code = raw; else payload.code = raw;
        data = await postAuthJson("auth/mfa/verify", payload, { Accept: "application/json" });
      }
      await handleSignInOutcome(data, box, { onPasswordChange, currentPassword });
    } catch (err) { say(box, entAuthErrorText(err), false); } finally { SW.idle(verifyBtn); }
  } } }, h("p", { class: "muted" }, SW.t("ent_signin_mfa_required")), providerSelect, codeField, h("div", { class: "ent__actions" }, verifyBtn, passkeyBtn), passkeyNotice, box);
}

export function enterpriseSignInCard() {
  const box = sbox(), entCfg = (S && S.enterprise) || {}, cardBody = h("div", { class: "ent__form" });
  const hash = location.hash || "", hashQueryIdx = hash.indexOf("?");
  const locParams = new URLSearchParams(location.search || ""), hashParams = hashQueryIdx >= 0 ? new URLSearchParams(hash.slice(hashQueryIdx + 1)) : new URLSearchParams();
  const readParam = (k) => locParams.get(k) || hashParams.get(k) || "";
  const pkceQuery = {};
  for (const k of ["redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type"]) { const v = readParam(k); if (v) pkceQuery[k] = v; }
  const pkceQs = new URLSearchParams(pkceQuery).toString();
  const back = signInReturn(), ssoQs = new URLSearchParams({ ...pkceQuery, ...(back ? { next: back } : {}) }).toString();
  const showPasswordChange = (cp, mfa) => cardBody.replaceChildren(buildPasswordChangeForm(box, cp, mfa));
  const showMfaChallenge = (tok, cp, opts = []) => cardBody.replaceChildren(buildMfaForm(box, pkceQuery, tok, cp, opts, showPasswordChange));
  const userField = SW.field({ label: SW.t("ent_signin_username"), name: "username", mono: true, check: (v) => (v.trim() ? null : SW.t("ent_user_error_username")) });
  const passField = SW.field({ label: SW.t("ent_signin_password"), name: "password", type: "secret" });
  const ldapToggle = entCfg.ldap_sso ? SW.toggle({ label: SW.t("ent_toggle_ldap_sso"), checked: false }) : null;
  const submitBtn = SW.btn(SW.t("ent_signin_submit"), { cls: "btn--primary", type: "submit" });
  const samlBtn = entCfg.saml_sso ? SW.btn(SW.t("ent_signin_sso_saml"), { cls: "btn--ghost", run: () => location.assign("/auth/saml/login" + (ssoQs ? "?" + ssoQs : "")) }) : null;
  const oidcBtn = entCfg.oidc_sso ? SW.btn(SW.t("ent_signin_sso"), { cls: "btn--ghost", run: () => location.assign("/auth/oidc/login" + (ssoQs ? "?" + ssoQs : "")) }) : null;
  const passkeySlot = h("div", { class: "ent__form" });
  const actionsRow = h("div", { class: "ent__actions" }, submitBtn, samlBtn, oidcBtn);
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
      await handleSignInOutcome(data, box, { onPasswordChange: showPasswordChange, onMfaChallenge: showMfaChallenge, currentPassword: p });
    } catch (err) { say(box, entAuthErrorText(err), false); } finally { SW.idle(submitBtn); }
  } } }, userField, passField, ldapToggle, actionsRow, passkeySlot, box);
  cardBody.replaceChildren(form);
  const mfaTokenFromLoc = readParam("mfa_token");
  if (mfaTokenFromLoc) showMfaChallenge(mfaTokenFromLoc, "");
  else {
    fetch("/setup/api/auth/factors/available", { credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : null))
      .then((avail) => {
        const provs = (avail && Array.isArray(avail.providers)) ? avail.providers : [];
        const hasFirstPasskey = provs.some((p) => p && p.ui && p.ui.input_kind === "webauthn" && Array.isArray(p.roles) && p.roles.includes("first"));
        if (!hasFirstPasskey || !form.isConnected) return;
        const envProblem = passkeyEnvProblem();
        const passkeyBtn = SW.btn(SW.t("ent_passkey_signin_btn"), {
          cls: "btn--ghost",
          run: async () => {
            SW.busy(passkeyBtn, SW.t("common_working"));
            try {
              const beginRes = await postAuthJson("auth/factor/begin", { provider: "webauthn", ...pkceQuery });
              const chData = (beginRes.challenge && beginRes.challenge.data) || {};
              const credential = await passkeyGet(chData.publicKey);
              const data = await postAuthJson("auth/factor/verify", {
                pending_ref: beginRes.pending_ref,
                provider: "webauthn",
                proof: { challenge_id: chData.challenge_id, credential },
                ...pkceQuery,
              });
              await handleSignInOutcome(data, box, { onPasswordChange: showPasswordChange, onMfaChallenge: showMfaChallenge });
            } catch (err) { say(box, entAuthErrorText(err), false); } finally { SW.idle(passkeyBtn); }
          },
        });
        if (envProblem) passkeyBtn.disabled = true;
        actionsRow.append(passkeyBtn);
        if (envProblem) passkeySlot.replaceChildren(h("p", { class: "muted ent__passkey-note" }, SW.t(envProblem)));
      })
      .catch(() => {});
  }
  return h("section", { class: "card ent__signin" }, h("h2", {}, SW.t("ent_signin_title")),
    h("p", { class: "muted" }, SW.t("ent_signin_subtitle", { hub: (S && S.server_name) || "" })), cardBody);
}

export function passkeyBadgeEl(cred) {
  if (!cred || (cred.backup_eligible == null && cred.synced == null && cred.device_bound == null)) return null;
  const isSynced = cred.synced != null ? Boolean(cred.synced)
    : cred.device_bound != null ? !cred.device_bound
    : Boolean(cred.backup_eligible);
  return SW.status("note", { small: true, text: SW.t(isSynced ? "ent_passkey_badge_synced" : "ent_passkey_badge_device_bound") });
}

export function buildPasskeysSection(passkeyBox, enrolled = null) {
  const me = (S && typeof S.enterprise_user === "object" && S.enterprise_user) || null;
  const ssoAccount = !!(me && me.source && me.source !== "local");
  const listWrap = h("div", { class: "ent__form" });
  const recoveryOut = h("div");
  const phrRequired = !!(me && (me.phr_enroll_required || (Array.isArray(me.restrictions) && me.restrictions.includes("enrol_phr"))));
  const phrBanner = phrRequired ? h("div", { class: "banner banner--warn banner--inline", role: "status" },
    h("p", { class: "banner__text", textContent: SW.t("ent_passkey_phr_enroll_required") })) : null;
  let hasAnyActiveFactor = !!(me && me.mfa_enabled);

  const loadPasskeys = async () => {
    try {
      const res = await api("auth/factors");
      const creds = Array.isArray(res && res.credentials) ? res.credentials : [];
      hasAnyActiveFactor = hasAnyActiveFactor || creds.some((c) => c && c.state !== "revoked" && (c.type === "webauthn" || c.type === "totp"));
      const passkeys = creds.filter((c) => c && c.type === "webauthn" && c.state !== "revoked");
      if (!passkeys.length) {
        listWrap.replaceChildren(SW.empty({ icon: "shield", title: SW.t("ent_passkey_empty_title"), text: SW.t("ent_passkey_empty_text") }));
        return;
      }
      listWrap.replaceChildren(h("ul", { class: "ent__passkey-list" }, passkeys.map((c) => {
        const name = c.name || SW.t("ent_passkey_unnamed");
        const removeBtn = SW.btn(SW.t("common_remove"), {
          cls: "danger",
          run: async () => {
            const ok = await SW.ask({
              ...destroy("ent_passkey_revoke_title", "ent_passkey_revoke_text", "common_remove", { name }),
              run: async (_v, { result }) => {
                try { await api(`auth/factors/${encodeURIComponent(c.id)}/revoke`, {}); return true; }
                catch (e) { SW.result(result, "bad", entAuthErrorText(e)); return false; }
              },
            });
            if (ok) { say(passkeyBox, SW.t("ent_passkey_revoked"), true); await loadPasskeys(); }
          },
        });
        return h("li", { class: "ent__passkey-item" },
          h("div", { class: "ent__passkey-meta" },
            h("div", { class: "ent__passkey-head" }, h("span", { class: "ent__passkey-name", textContent: name }), passkeyBadgeEl(c)),
            h("span", { class: "ent__passkey-dates" },
              SW.t("ent_passkey_created_label", { at: entFmtTime(c.created_at) }),
              " · ",
              SW.t("ent_passkey_last_used_label", { at: entFmtTime(c.last_used_at) }))),
          removeBtn);
      })));
    } catch (err) {
      if (err && err.locked) return;
      say(passkeyBox, entAuthErrorText(err), false);
    }
  };

  const envProblem = passkeyEnvProblem();
  const registerBtn = SW.btn(SW.t("ent_passkey_register_btn"), {
    cls: "btn--primary",
    run: async () => {
      const needEnrolCode = !hasAnyActiveFactor || phrRequired;   // the server asks again of a session held for a passkey
      const nameField = SW.field({ label: SW.t("ent_passkey_name_label"), name: "passkey_name", value: SW.t("ent_passkey_name_default") });
      const codeHint = hasAnyActiveFactor ? "ent_mfa_enrol_code_again" : "ent_mfa_enrol_code_text";   // no "first" for an account that has a factor
      const codeField = needEnrolCode ? entryField({ label: SW.t("ent_mfa_enrol_code"), name: "enrol_code", mono: true }, codeHint) : null;
      const fields = [nameField, codeField].filter(Boolean);
      const asked = await SW.ask({
        kind: "entry",
        title: SW.t("ent_passkey_register_title"),
        text: SW.t("ent_passkey_register_text"),
        fields,
        confirm: SW.t("ent_passkey_register_btn"),
        run: async () => {
          const name = nameField._control.value.trim() || SW.t("ent_passkey_name_default");
          const enrolCode = codeField ? codeField._control.value.trim() : "";
          if (needEnrolCode && !enrolCode) return false;
          return { name, enrolCode };
        },
      });
      if (!asked) return;
      SW.busy(registerBtn, SW.t("common_working"));
      try {
        const beginPayload = { provider: "webauthn" };
        if (asked.enrolCode) beginPayload.enrol_code = asked.enrolCode;
        const beginRes = await api("auth/factors/enrol/begin", beginPayload);
        const chData = (beginRes && beginRes.data) || {};
        const credential = await passkeyCreate(chData.publicKey);
        const confRes = await api("auth/factors/enrol/confirm", {
          provider: "webauthn",
          proof: { challenge_id: chData.challenge_id, name: asked.name, credential },
        });
        const codes = Array.isArray(confRes && confRes.recovery_codes) ? confRes.recovery_codes : [];
        if (codes.length) {
          recoveryOut.replaceChildren(
            h("p", { class: "muted", textContent: SW.t("ent_mfa_recovery_label") }),
            h("ul", { class: "ent__recovery-list" }, codes.map((c) => h("li", { class: "ent__recovery-item", textContent: c }))),
          );
        }
        say(passkeyBox, SW.t("ent_passkey_registered"), true);
        if (enrolled) enrolled();
        await loadPasskeys();
      } catch (err) { say(passkeyBox, entAuthErrorText(err), false); } finally { SW.idle(registerBtn); }
    },
  });
  if (envProblem) registerBtn.disabled = true;

  if (!ssoAccount) loadPasskeys();
  return h("section", { class: "card" },
    h("h2", {}, SW.t("ent_passkey_section_title")),
    phrBanner,
    ssoAccount
      ? h("p", { class: "muted", textContent: SW.t("ent_mfa_idp_handled") })
      : h("div", { class: "ent__form" },
        h("div", { class: "ent__actions" }, registerBtn),
        envProblem ? h("p", { class: "muted ent__passkey-note" }, SW.t(envProblem)) : null,
        recoveryOut,
        listWrap),
    passkeyBox);
}
