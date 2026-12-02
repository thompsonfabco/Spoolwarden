// The Enterprise section: multi-user sign-in, role permissions, SSO (LDAP/LDAPS & SAML), certificates and user activity.
// Loaded after setup.js; everything from the server goes in through textContent, never innerHTML.
"use strict";

const ENT_TOGGLES = [
  "multiuser_login",
  "setup_code_fallback",
  "rbac",
  "local_accounts",
  "ldap_sso",
  "saml_sso",
  "activity_audit",
  "cert_management",
  "allow_legacy_device_tokens",
  "mfa_enabled",
  "mfa_require_admins",
  "mfa_require_all_local",
  "siem_forwarding",
  "oidc_sso",
  "scim_enabled",
  "acme_enabled",
  "mtls_enabled",
];

const ENT_PERM_LEVELS = ["NA", "RO", "RW"];
const ENT_OIDC_DEFAULT_SCOPES = ["openid", "pro" + "file", "email", "groups"].join(" ");

const entNormLevel = (v) => {
  if (v === 0 || v === "0" || v === "NA") return "NA";
  if (v === 1 || v === "1" || v === "RO") return "RO";
  if (v === 2 || v === "2" || v === "RW") return "RW";
  return null;
};

const entFmtTime = (v) => {
  if (!v) return "—";
  if (typeof v === "number") return fmtDate(v) || "—";
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? String(v) : d.toLocaleString();
};

const ENT_DEFAULT_SECTIONS = [
  { id: "overview", labelKey: "nav_overview", functions: ["view"] },
  { id: "printers", labelKey: "nav_printers", functions: ["view", "manage", "test"] },
  { id: "spools", labelKey: "nav_spools", functions: ["view", "edit", "load"] },
  { id: "analytics", labelKey: "nav_analytics", functions: ["view", "export"] },
  { id: "recent", labelKey: "nav_recently_added", functions: ["view", "edit"] },
  { id: "devices", labelKey: "nav_devices", functions: ["view", "pair", "revoke"] },
  { id: "pre" + "sets", labelKey: "nav_slicer_presets", functions: ["view", "build"] },
  { id: "features", labelKey: "nav_features", functions: ["view", "toggle"] },
  { id: "settings", labelKey: "nav_settings", functions: ["view", "edit"] },
  { id: "flash", labelKey: "nav_flash_device", functions: ["flash"] },
  { id: "updates", labelKey: "nav_updates", functions: ["view", "apply"] },
  { id: "logs", labelKey: "nav_logs", functions: ["view", "export"] },
  { id: "enterprise", labelKey: "nav_enterprise", functions: ["view", "manage"] },
];

let entSubTab = "overview";
let entActFilters = { user: "", category: "" };

const entSubTabFromHash = () => {
  const part = location.hash.slice(1).split("/")[1] || "";
  return ["overview", "users", "sso", "certs", "activity"].includes(part) ? part : entSubTab;
};

// ----- Sign-in screen (rendered when S.enterprise.login_required is true) -----
function entAuthErrorText(err) {
  const code = (err && err.data && (err.data.code || err.data.error)) || (err && err.message) || "";
  if (code === "ent_db_unavailable") return SW.t("ent_db_unavailable_banner");
  if (code === "admins_local_only") return SW.t("ent_auth_admins_local_only_denied");
  if (code === "step_up_unavailable") return SW.t("ent_auth_step_up_unavailable");
  return (err && err.message) || SW.t("ent_signin_failed");
}

// An SSO session short of a floor or of freshness steps up only by signing in again at its identity provider.
function entReauthAtIdp(errData) {
  const provider = errData && errData.provider === "saml" ? "saml" : "oidc";
  const aal = Number(errData && errData.required_aal) || 1;     // how strong a sign-in the provider is asked for
  const next = location.pathname + location.search + location.hash;
  return SW.ask({
    title: SW.t("ent_auth_step_up_title"),
    text: SW.t("ent_auth_step_up_reauth_text"),
    confirm: SW.t("ent_auth_step_up_reauth_btn"),
    run: async () => {
      location.assign(`/auth/${provider}/login?next=${encodeURIComponent(next)}&reauth=${aal}`);
      return false;
    },
  }).then(() => false);
}

// A provider sign-in again that still fell short comes back here with `sso_error=step_up_unavailable`: say so once
// and take the marker out of the address.
function entSsoErrorNotice() {
  const params = new URLSearchParams(location.search || "");
  if (params.get("sso_error") !== "step_up_unavailable") return;
  params.delete("sso_error");
  const qs = params.toString();
  history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "") + location.hash);
  SW.toast(SW.t("ent_auth_step_up_sso_unavailable"), "bad");
}
document.addEventListener("DOMContentLoaded", entSsoErrorNotice);   // after the shell, which adds the toast area

function entStepUpDialog(errData) {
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
        const proof = provider === "recovery" ? { recovery_code: val } : { code: val };
        await api("auth/step-up/verify", { provider, proof });
        return true;
      } catch (e) {
        SW.result(result, "bad", entAuthErrorText(e));
        return false;
      }
    },
  });
}

function enterpriseSignInCard() {
  const box = sbox();
  const entCfg = (S && S.enterprise) || {};
  const cardBody = h("div", { class: "ent__form" });

  const hash = location.hash || "";
  const hashQueryIdx = hash.indexOf("?");
  const locParams = new URLSearchParams(location.search || "");
  const hashParams = hashQueryIdx >= 0 ? new URLSearchParams(hash.slice(hashQueryIdx + 1)) : new URLSearchParams();
  const readParam = (k) => locParams.get(k) || hashParams.get(k) || "";
  const pkceQuery = {};
  for (const k of ["redirect_uri", "code_challenge", "code_challenge_method", "state", "client_type"]) {
    const v = readParam(k);
    if (v) pkceQuery[k] = v;
  }
  const pkceQs = new URLSearchParams(pkceQuery).toString();

  const postAuthJson = async (path, payload, extraHeaders = {}) => {
    const r = await fetch("/setup/api/" + path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...extraHeaders },
      body: JSON.stringify(payload),
    });
    let data = {};
    try { data = await r.json(); } catch {}
    if (!r.ok || data.error) {
      throw Object.assign(new Error(data.error || `HTTP ${r.status}`), { data, status: r.status });
    }
    return data;
  };

  const showPasswordChange = (currentPassword, mfaEnrollRequired = false) => {
    box.replaceChildren();
    const curPw = SW.field({ label: SW.t("ent_pw_current"), name: "current_password", type: "secret", value: currentPassword || "" });
    const newPw = SW.field({ label: SW.t("ent_pw_new"), name: "new_password", type: "secret" });
    const confPw = SW.field({ label: SW.t("ent_pw_confirm"), name: "confirm_password", type: "secret" });
    const savePwBtn = SW.btn(SW.t("ent_pw_change_btn"), { cls: "btn--primary", type: "submit" });
    const pwForm = h("form", { class: "ent__form", on: { submit: async (e) => {
      e.preventDefault();
      if (!curPw._control.value || !newPw._control.value) {
        say(box, SW.t("ent_pw_error_empty"), false);
        return;
      }
      if (newPw._control.value !== confPw._control.value) {
        say(box, SW.t("ent_pw_error_mismatch"), false);
        return;
      }
      SW.busy(savePwBtn, SW.t("common_working"));
      try {
        await postAuthJson("auth/change-password", {
          current_password: curPw._control.value,
          new_password: newPw._control.value,
        });
        curPw._control.value = "";
        newPw._control.value = "";
        confPw._control.value = "";
        if (mfaEnrollRequired) {
          say(box, SW.t("ent_signin_mfa_required"), true);
          location.hash = "#enterprise";
        }
        await refresh();
      } catch (err) {
        say(box, entAuthErrorText(err), false);
      } finally {
        SW.idle(savePwBtn);
      }
    } } },
      h("p", { class: "muted" }, SW.t("ent_signin_password_change_required")),
      curPw,
      newPw,
      confPw,
      h("div", { class: "ent__actions" }, savePwBtn),
      box);
    cardBody.replaceChildren(pwForm);
  };

  const showMfaChallenge = (mfaToken, currentPassword, options = []) => {
    box.replaceChildren();
    const opts = Array.isArray(options) ? options : [];
    const customProvider = opts.find((o) => o && o.id && o.id !== "totp" && o.id !== "recovery") || null;
    const providerSelect = opts.length > 1
      ? SW.field({
          label: SW.t("ent_mfa_confirm_code"),
          name: "factor_provider",
          type: "select",
          value: opts[0].id,
          options: opts.map((o) => ({
            value: o.id,
            label: (o.ui && o.ui.label_key) ? SW.t(o.ui.label_key) : o.id,
          })),
        })
      : null;
    const codeField = SW.field({ label: SW.t("ent_mfa_confirm_code"), name: "mfa_code", mono: true });
    const verifyBtn = SW.btn(SW.t("ent_mfa_confirm_btn"), { cls: "btn--primary", type: "submit" });
    const mfaForm = h("form", { class: "ent__form", on: { submit: async (e) => {
      e.preventDefault();
      const raw = codeField._control.value.trim();
      if (!raw) { say(box, SW.t("ent_signin_mfa_required"), false); return; }
      SW.busy(verifyBtn, SW.t("common_working"));
      try {
        let data;
        const chosen = providerSelect ? providerSelect._control.value : (customProvider ? customProvider.id : "");
        if (chosen && chosen !== "totp" && chosen !== "recovery") {
          data = await postAuthJson("auth/factor/verify", {
            pending_ref: mfaToken,
            provider: chosen,
            proof: { code: raw },
            ...pkceQuery,
          }, { Accept: "application/json" });
        } else {
          const payload = { mfa_token: mfaToken, ...pkceQuery };
          if (chosen === "recovery" || !/^\d{6}$/.test(raw)) payload.recovery_code = raw;
          else payload.code = raw;
          data = await postAuthJson("auth/mfa/verify", payload, { Accept: "application/json" });
        }
        // a client sign-in (PC sync, Android): the Hub's "allow this sign-in?" page issues the code, never this reply
        if (typeof data.redirect_uri === "string" && data.redirect_uri.startsWith("/auth/client-login/consent?")) {
          location.assign(data.redirect_uri);
          return;
        }
        if (data.must_change_password) {
          showPasswordChange(currentPassword, !!data.mfa_enroll_required);
          return;
        }
        await refresh();
      } catch (err) {
        say(box, entAuthErrorText(err), false);
      } finally {
        SW.idle(verifyBtn);
      }
    } } },
      h("p", { class: "muted" }, SW.t("ent_signin_mfa_required")),
      providerSelect,
      codeField,
      h("div", { class: "ent__actions" }, verifyBtn),
      box);
    cardBody.replaceChildren(mfaForm);
  };

  const userField = SW.field({ label: SW.t("ent_signin_username"), name: "username", mono: true,
    check: (v) => (v.trim() ? null : SW.t("ent_user_error_username")) });
  const passField = SW.field({ label: SW.t("ent_signin_password"), name: "password", type: "secret" });
  const ldapToggle = entCfg.ldap_sso
    ? SW.toggle({ label: SW.t("ent_toggle_ldap_sso"), checked: false })
    : null;
  const submitBtn = SW.btn(SW.t("ent_signin_submit"), { cls: "btn--primary", type: "submit" });
  const samlHref = "/auth/saml/login" + (pkceQs ? "?" + pkceQs : "");
  const oidcHref = "/auth/oidc/login" + (pkceQs ? "?" + pkceQs : "");
  const samlBtn = entCfg.saml_sso
    ? SW.btn(SW.t("ent_signin_sso_saml"), { cls: "btn--ghost", run: () => { location.assign(samlHref); } })
    : null;
  const oidcBtn = entCfg.oidc_sso
    ? SW.btn(SW.t("ent_signin_sso"), { cls: "btn--ghost", run: () => { location.assign(oidcHref); } })
    : null;

  const form = h("form", { class: "ent__form", on: { submit: async (e) => {
    e.preventDefault();
    const u = userField._control.value.trim();
    const p = passField._control.value;
    if (!u || !p) { say(box, SW.t("ent_signin_error_empty"), false); return; }
    SW.busy(submitBtn, SW.t("common_working"));
    try {
      const payload = { username: u, password: p, ...pkceQuery };
      if (ldapToggle) payload.provider = ldapToggle._control.checked ? "ldap" : "local";
      const data = await postAuthJson("auth/login", payload);
      passField._control.value = "";
      if (typeof data.redirect_uri === "string" && data.redirect_uri.startsWith("/auth/client-login/consent?")) {
        location.assign(data.redirect_uri);
        return;
      }
      if (data.mfa_required && (data.mfa_token || data.pending_ref)) {
        showMfaChallenge(data.mfa_token || data.pending_ref, p, data.options || []);
        return;
      }
      if (data.must_change_password) {
        showPasswordChange(p, !!data.mfa_enroll_required);
        return;
      }
      if (data.mfa_enroll_required) {
        say(box, SW.t("ent_signin_mfa_required"), true);
        location.hash = "#enterprise";
        await refresh();
        return;
      }
      await refresh();
    } catch (err) {
      say(box, entAuthErrorText(err), false);
    } finally {
      SW.idle(submitBtn);
    }
  } } },
    userField,
    passField,
    ldapToggle,
    h("div", { class: "ent__actions" }, submitBtn, samlBtn, oidcBtn),
    box);

  cardBody.replaceChildren(form);
  const mfaTokenFromLoc = readParam("mfa_token");
  if (mfaTokenFromLoc) {
    showMfaChallenge(mfaTokenFromLoc, "");
  }
  return h("section", { class: "card ent__signin" },
    h("h2", {}, SW.t("ent_signin_title")),
    h("p", { class: "muted" }, SW.t("ent_signin_subtitle", { hub: (S && S.server_name) || "" })),
    cardBody);
}

// ----- Overview, Toggles, Sessions/Password Policy & My Security -----
function entNumField(labelKey, name, val, min = 0) {
  return SW.field({
    label: SW.t(labelKey),
    name,
    type: "number",
    mono: true,
    value: val != null ? String(val) : "0",
    check: (v) => {
      const n = Number(v);
      return Number.isInteger(n) && n >= min ? null : SW.t("ent_policy_error_int", { min });
    },
  });
}

function entDatabaseCard(db) {
  if (!db || typeof db !== "object") return null;
  const kvRow = (key, val) => h("div", { class: "kv__row" },
    h("dt", { class: "kv__key", textContent: SW.t(key) }),
    h("dd", { class: "kv__value mono", textContent: val != null && val !== "" ? String(val) : "—" }));
  const modeLabel = db.mode === "remote" ? SW.t("ent_db_panel_mode_remote") : SW.t("ent_db_panel_mode_local");
  const statusLine = db.connected
    ? SW.t("ent_db_check_ok", {
        major: db.pg_major != null ? String(db.pg_major) : "—",
        schema: db.schema_version != null ? String(db.schema_version) : "—",
        used: db.pool_used != null ? String(db.pool_used) : "0",
        max: db.pool_max != null ? String(db.pool_max) : "0",
      })
    : SW.t("ent_db_unavailable_banner");
  let drillVal = "—";
  if (db.last_drill && typeof db.last_drill === "object") {
    if (db.last_drill.ok) {
      drillVal = SW.t("ent_db_check_drill_ok", { at: entFmtTime(db.last_drill.at) });
    } else {
      drillVal = SW.t("ent_db_check_drill_failed", {
        failures: String(db.last_drill.failures_in_a_row ?? 1),
        reason: String(db.last_drill.reason || "—"),
      });
    }
  } else if (typeof db.last_drill === "string" && db.last_drill) {
    drillVal = entFmtTime(db.last_drill);
  }
  const banners = [];
  if (!db.connected) {
    banners.push(h("div", { class: "banner banner--bad banner--inline", role: "status" },
      h("p", { class: "banner__text", textContent: SW.t("ent_db_unavailable_banner") })));
  }
  if (db.break_glass) {
    banners.push(h("div", { class: "banner banner--warn banner--inline", role: "status" },
      h("p", { class: "banner__text", textContent: SW.t("ent_db_check_break_glass") })));
  }
  if (db.restore_incomplete) {
    banners.push(h("div", { class: "banner banner--bad banner--inline", role: "status" },
      h("p", { class: "banner__text", textContent: SW.t("ent_db_check_restore_incomplete", { step: String(db.restore_incomplete) }) })));
  }
  return h("section", { class: "card" },
    h("div", { class: "ent__role-head" },
      h("h2", {}, SW.t("ent_db_panel_title")),
      SW.status(db.connected ? "ok" : "bad", { small: true, text: modeLabel })),
    ...banners,
    h("p", { class: "muted", textContent: statusLine }),
    h("dl", { class: "kv" },
      kvRow("ent_db_panel_schema", db.schema_version != null ? String(db.schema_version) : "—"),
      kvRow("ent_db_panel_last_drill", drillVal),
      kvRow("ent_db_panel_spool", String(db.spool_backlog ?? 0))));
}

function entOverviewPanel(data, out) {
  const box = boxFor("ent:toggles");
  const polBox = boxFor("ent:policy");
  const mfaBox = boxFor("ent:mfa");
  const pwBox = boxFor("ent:pw");
  const toggles = data.toggles || {};
  const policy = data.policy || {};
  const sessionsPol = policy.sessions || {};
  const pwPol = policy.password || {};

  const switches = {};
  const toggleEls = ENT_TOGGLES.map((key) => {
    const t = SW.toggle({
      label: SW.t("ent_toggle_" + key),
      hint: SW.t("ent_toggle_" + key + "_hint"),
      checked: !!toggles[key],
    });
    t._control.name = key;
    switches[key] = t;
    return t;
  });
  const adminsLocalOnly = SW.toggle({
    label: SW.t("ent_policy_admins_local_only"),
    hint: SW.t("ent_policy_admins_local_only_help"),
    checked: !!(toggles.admins_local_only ?? policy.admins_local_only),
  });
  adminsLocalOnly._control.name = "admins_local_only";
  switches.admins_local_only = adminsLocalOnly;
  toggleEls.push(adminsLocalOnly);

  const collectToggles = () => {
    const nextToggles = {};
    for (const key of ENT_TOGGLES) nextToggles[key] = !!switches[key]._control.checked;
    nextToggles.admins_local_only = !!adminsLocalOnly._control.checked;
    return nextToggles;
  };

  const clientAbsS = entNumField("ent_pol_client_abs_s", "client_abs_s", sessionsPol.client_abs_s ?? 7776000, 60);
  const maxSessions = entNumField("ent_pol_max_sessions", "max_sessions_per_user", sessionsPol.max_sessions_per_user ?? 10, 1);
  const historyCount = entNumField("ent_pol_history_count", "history_count", pwPol.history_count ?? 5, 0);
  const checkCommon = SW.toggle({ label: SW.t("ent_pol_check_common"), checked: pwPol.check_common !== false });
  const maxAgeDays = entNumField("ent_pol_max_age_days", "max_age_days", pwPol.max_age_days ?? 0, 0);
  const ipRateMax = entNumField("ent_pol_ip_rate_max", "ip_rate_max", pwPol.ip_rate_max ?? 20, 1);
  const ipRateWin = entNumField("ent_pol_ip_rate_window_s", "ip_rate_window_s", pwPol.ip_rate_window_s ?? 300, 1);
  // The role of devices paired before multi-user login, when "Allow legacy device tokens" lets them in
  const devPol = policy.devices || {};
  const legacyIds = Object.keys((data.rbac && data.rbac.builtin_roles) || {});
  const curLegacy = devPol.legacy_role || "sync";
  if (!legacyIds.includes(curLegacy)) legacyIds.push(curLegacy);
  const legacyRole = SW.field({ label: SW.t("ent_pol_legacy_role"), hint: SW.t("ent_pol_legacy_role_hint"),
    name: "legacy_role", type: "select", value: curLegacy, options: legacyIds.map((id) => ({ value: id, label: id })) });

  const collectPolicy = () => ({
    ...policy,
    sessions: {
      ...sessionsPol,
      client_abs_s: Number(clientAbsS._control.value),
      max_sessions_per_user: Number(maxSessions._control.value),
    },
    password: {
      ...pwPol,
      history_count: Number(historyCount._control.value),
      check_common: !!checkCommon._control.checked,
      max_age_days: Number(maxAgeDays._control.value),
      ip_rate_max: Number(ipRateMax._control.value),
      ip_rate_window_s: Number(ipRateWin._control.value),
    },
    devices: { ...devPol, legacy_role: legacyRole._control.value },
  });

  const saveBtn = SW.btn(SW.t("common_save"), { cls: "btn--primary", run: () => {
    change(box, "enterprise/toggles", { toggles: collectToggles(), policy: collectPolicy() }, () => say(box, SW.t("ent_toggles_saved"), true));
  } });

  const savePolBtn = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => {
    change(polBox, "enterprise/toggles", { toggles: collectToggles(), policy: collectPolicy() }, () => say(polBox, SW.t("ent_policy_saved"), true));
  } });

  const revokeAllBtn = SW.btn(SW.t("ent_sessions_revoke_all"), { cls: "danger", run: () => {
    asking(polBox, "enterprise/sessions/revoke-all", {
      title: SW.t("ent_sessions_revoke_all_title"),
      text: SW.t("ent_sessions_revoke_all_text"),
      confirm: SW.t("ent_sessions_revoke_all"),
    }, () => ({}), () => say(polBox, SW.t("ent_sessions_revoked_all"), true));
  } });

  // My Security: MFA Enrollment & Self-Service Password Change
  const mfaPreview = h("div", { class: "ent__form" });
  let qrBlobUrl = null;
  const clearQrUrl = () => {
    if (qrBlobUrl) { URL.revokeObjectURL(qrBlobUrl); qrBlobUrl = null; }
  };

  // the signed-in account: an SSO or LDAP one has its MFA at its identity provider, so no local enrollment is offered
  const me = (S && typeof S.enterprise_user === "object" && S.enterprise_user) || null;
  const ssoAccount = !!(me && me.source && me.source !== "local");

  const enrollBtn = SW.btn(SW.t("ent_mfa_enroll_btn"), { cls: "btn--primary", run: async () => {
    let payload = {};
    if (!(me && me.mfa_enabled)) {
      // a first enrollment needs the one-time code an administrator issued
      const codeField = entryField({ label: SW.t("ent_mfa_enrol_code"), name: "enrol_code", mono: true }, "ent_mfa_enrol_code_text");
      const enrolCode = await SW.ask({
        kind: "entry",
        title: SW.t("ent_mfa_enroll_btn"),
        text: SW.t("ent_mfa_enrol_code_text"),
        fields: [codeField],
        confirm: SW.t("ent_mfa_enroll_btn"),
        run: async () => codeField._control.value.trim(),
      });
      if (!enrolCode) return;
      payload = { enrol_code: enrolCode };
    }
    SW.busy(enrollBtn, SW.t("common_working"));
    try {
      const r = await api("auth/mfa/enroll", payload);
      clearQrUrl();
      const qrKids = [];
      if (r.qr_svg) {
        qrBlobUrl = URL.createObjectURL(new Blob([r.qr_svg], { type: "image/svg+xml" }));
        qrKids.push(h("img", { class: "ent__qr-img", src: qrBlobUrl, alt: SW.t("ent_mfa_qr_alt") }));
      }
      const secretBox = h("div", { class: "ent__form" },
        r.secret ? h("div", {}, h("span", { class: "muted", textContent: SW.t("ent_mfa_secret_label") }), h("pre", { class: "code__text", textContent: r.secret })) : null);
      const codes = Array.isArray(r.recovery_codes) ? r.recovery_codes : [];
      const codesEl = codes.length
        ? h("div", {},
            h("p", { class: "muted", textContent: SW.t("ent_mfa_recovery_label") }),
            h("ul", { class: "ent__recovery-list" }, codes.map((c) => h("li", { class: "ent__recovery-item", textContent: c }))))
        : null;
      const totpCode = SW.field({ label: SW.t("ent_mfa_confirm_code"), name: "mfa_code", mono: true });
      const confirmBtn = SW.btn(SW.t("ent_mfa_confirm_btn"), { cls: "btn--primary", run: async () => {
        SW.busy(confirmBtn, SW.t("common_working"));
        try {
          const conf = await api("auth/mfa/confirm", { code: totpCode._control.value.trim() });
          clearQrUrl();
          const confCodes = Array.isArray(conf && conf.recovery_codes) ? conf.recovery_codes : [];
          if (confCodes.length) {
            mfaPreview.replaceChildren(
              h("div", {},
                h("p", { class: "muted", textContent: SW.t("ent_mfa_recovery_label") }),
                h("ul", { class: "ent__recovery-list" }, confCodes.map((c) => h("li", { class: "ent__recovery-item", textContent: c })))));
          } else {
            mfaPreview.replaceChildren();
          }
          say(mfaBox, SW.t("ent_mfa_confirmed"), true);
        } catch (err) {
          say(mfaBox, err.message, false);
        } finally {
          SW.idle(confirmBtn);
        }
      } });
      mfaPreview.replaceChildren(
        h("div", { class: "ent__qr-wrap" }, ...qrKids, secretBox),
        codesEl,
        totpCode,
        h("div", { class: "ent__actions" }, confirmBtn));
      say(mfaBox, SW.t("ent_mfa_enrolled_hint"), true);
    } catch (err) {
      say(mfaBox, err.message, false);
    } finally {
      SW.idle(enrollBtn);
    }
  } });

  const disableMfaBtn = SW.btn(SW.t("ent_mfa_disable_btn"), { cls: "danger", run: async () => {
    const codeField = SW.field({ label: SW.t("ent_mfa_confirm_code"), name: "mfa_disable_code", mono: true, optional: true });
    const pwField = SW.field({ label: SW.t("ent_signin_password"), name: "password", type: "secret", optional: true });
    const outRes = await SW.ask({
      title: SW.t("ent_mfa_disable_title"),
      text: SW.t("ent_mfa_disable_text"),
      fields: [pwField, codeField],
      confirm: SW.t("ent_mfa_disable_btn"),
      run: async (_values, { result }) => {
        const payload = {};
        const c = codeField._control.value.trim();
        const p = pwField._control.value;
        if (c) payload.code = c;
        if (p) payload.password = p;
        try {
          return await api("auth/mfa/disable", payload);
        } catch (e) {
          SW.result(result, "bad", e.message);
          return false;
        }
      },
    });
    if (outRes) {
      clearQrUrl();
      mfaPreview.replaceChildren();
      say(mfaBox, SW.t("ent_mfa_disabled"), true);
    }
  } });

  const curPw = SW.field({ label: SW.t("ent_pw_current"), name: "current_password", type: "secret" });
  const newPw = SW.field({ label: SW.t("ent_pw_new"), name: "new_password", type: "secret" });
  const confPw = SW.field({ label: SW.t("ent_pw_confirm"), name: "confirm_password", type: "secret" });
  const changePwBtn = SW.btn(SW.t("ent_pw_change_btn"), { cls: "btn--primary", run: async () => {
    if (!curPw._control.value || !newPw._control.value) {
      say(pwBox, SW.t("ent_pw_error_empty"), false);
      return;
    }
    if (newPw._control.value !== confPw._control.value) {
      say(pwBox, SW.t("ent_pw_error_mismatch"), false);
      return;
    }
    SW.busy(changePwBtn, SW.t("common_working"));
    try {
      await api("auth/change-password", {
        current_password: curPw._control.value,
        new_password: newPw._control.value,
      });
      curPw._control.value = "";
      newPw._control.value = "";
      confPw._control.value = "";
      say(pwBox, SW.t("ent_pw_changed"), true);
    } catch (err) {
      say(pwBox, err.message, false);
    } finally {
      SW.idle(changePwBtn);
    }
  } });

  out.replaceChildren(
    h("section", { class: "card" },
      h("h2", {}, SW.t("ent_overview_title")),
      h("p", { class: "muted" }, SW.t("ent_overview_desc")),
      data.counts_locked ? lockNote("lock_hidden_note") : null),
    entDatabaseCard(data.database),
    h("section", { class: "card" },
      h("h2", {}, SW.t("ent_toggles_title")),
      h("div", { class: "ent__toggles" }, ...toggleEls),
      h("div", { class: "ent__actions" }, saveBtn),
      box),
    h("section", { class: "card" },
      h("h2", {}, SW.t("ent_policy_title")),
      h("div", { class: "ent__form" }, clientAbsS, maxSessions, historyCount, checkCommon, maxAgeDays, ipRateMax, ipRateWin,
        legacyRole),
      h("div", { class: "ent__actions" }, savePolBtn, revokeAllBtn),
      polBox),
    h("div", { class: "ent__grid" },
      h("section", { class: "card" },
        h("h2", {}, SW.t("ent_my_mfa_title")),
        ssoAccount
          ? h("p", { class: "muted", textContent: SW.t("ent_mfa_idp_handled") })
          : h("div", { class: "ent__actions" }, enrollBtn, disableMfaBtn),
        mfaPreview,
        mfaBox),
      h("section", { class: "card" },
        h("h2", {}, SW.t("ent_my_pw_title")),
        h("div", { class: "ent__form" }, curPw, newPw, confPw),
        h("div", { class: "ent__actions" }, changePwBtn),
        pwBox)));
}

// ----- Users & Roles -----
function entUserDialog(roles, existing, box) {
  const isEdit = !!existing;
  const roleOpts = (roles || []).map((r) => ({ value: r.id || r.name, label: r.name || r.id }));
  if (!roleOpts.length) {
    roleOpts.push(
      { value: "administrator", label: "administrator" },
      { value: "operator", label: "operator" },
      { value: "viewer", label: "viewer" },
    );
  }

  const username = SW.field({ label: SW.t("ent_user_field_username"), name: "username", mono: true,
    value: existing ? existing.username : "", disabled: isEdit,
    check: (v) => (v.trim() ? null : SW.t("ent_user_error_username")) });
  const display = SW.field({ label: SW.t("ent_user_field_display"), name: "display_name", optional: true,
    value: existing ? (existing.display_name || "") : "" });
  const role = SW.field({ label: SW.t("ent_user_field_role"), name: "role", type: "select",
    value: existing ? (existing.role || roleOpts[0].value) : roleOpts[0].value, options: roleOpts });
  const password = SW.field({ label: SW.t("ent_user_field_password"), name: "password", type: "secret",
    optional: isEdit, hint: isEdit ? SW.t("ent_user_field_password_hint") : undefined });
  const active = SW.check({ label: SW.t("ent_user_field_active"), name: "active",
    checked: existing ? existing.active !== false : true });

  const uid = existing ? (existing.id || existing.username) : "";
  const path = isEdit ? `enterprise/users/${encodeURIComponent(uid)}` : "enterprise/users";
  asking(box, path, {
    title: SW.t(isEdit ? "ent_users_edit" : "ent_users_add"),
    fields: [username, display, role, password],
    body: [active],
    confirm: SW.t("common_save"),
  }, () => {
    const body = {
      username: username._control.value.trim(),
      display_name: display._control.value.trim(),
      role: role._control.value,
      active: !!active._control.checked,
      enabled: !!active._control.checked,
    };
    if (!isEdit && password._control.value) body.password = password._control.value;
    return body;
  }, async () => {
    if (isEdit && password._control.value) {
      try {
        await api(`enterprise/users/${encodeURIComponent(uid)}/password`, {
          password: password._control.value,
          code: theCode(),
        });
      } catch (err) {
        say(box, err.message, false);
        return;
      }
    }
    say(box, SW.t("ent_user_saved"), true);
  });
}

function entPermSegment(name, value, labelText, onChange) {
  const seg = SW.segmented({
    legend: labelText,
    legendSr: true,
    name,
    value: ENT_PERM_LEVELS.includes(value) ? value : "NA",
    options: ENT_PERM_LEVELS.map((lvl) => ({ value: lvl, label: SW.t("ent_perm_" + lvl.toLowerCase()) })),
  });
  seg.addEventListener("change", (e) => {
    if (e.target && e.target.name === name) onChange(e.target.value);
  });
  return seg;
}

function entRoleCard(role, sections, box) {
  const roleId = role.id || role.name;
  const secLevels = {};
  for (const [k, v] of Object.entries(role.sections || {})) {
    const norm = entNormLevel(v);
    if (norm) secLevels[k] = norm;
  }
  const funcLevels = {};
  for (const [k, v] of Object.entries(role.functions || role.overrides || {})) {
    const norm = entNormLevel(v);
    if (norm) funcLevels[k] = norm;
  }
  const legacyPerms = role.permissions || {};
  const fnKey = (secId, fn) => (fn.includes(".") ? fn : `${secId}.${fn}`);

  const sectionRows = (sections || ENT_DEFAULT_SECTIONS).map((sec) => {
    const secLabel = sec.labelKey ? SW.t(sec.labelKey) : (sec.label || sec.id);
    const funcs = Array.isArray(sec.functions) && sec.functions.length ? sec.functions : ["view"];
    const secLegacy = legacyPerms[sec.id] && typeof legacyPerms[sec.id] === "object" ? legacyPerms[sec.id] : {};
    const currentVals = funcs.map((fn) => {
      const k = fnKey(sec.id, fn);
      return funcLevels[k] || funcLevels[fn] || entNormLevel(secLegacy[fn]) || entNormLevel(secLegacy[k]) || secLevels[sec.id] || "NA";
    });
    const masterVal = secLevels[sec.id] || (currentVals.every((v) => v === currentVals[0]) ? currentVals[0] : "NA");
    secLevels[sec.id] = ENT_PERM_LEVELS.includes(masterVal) ? masterVal : "NA";
    const funcSegs = {};

    const masterSeg = entPermSegment(`master-${roleId}-${sec.id}`, secLevels[sec.id], `${secLabel} ${SW.t("ent_perm_master")}`, (lvl) => {
      secLevels[sec.id] = lvl;
      for (const fn of funcs) {
        funcLevels[fnKey(sec.id, fn)] = lvl;
        const fSeg = funcSegs[fn];
        if (fSeg) {
          for (const inp of fSeg.querySelectorAll("input[type=radio]")) inp.checked = inp.value === lvl;
        }
      }
    });

    const funcEls = funcs.map((fn, idx) => {
      const initVal = currentVals[idx];
      const k = fnKey(sec.id, fn);
      funcLevels[k] = ENT_PERM_LEVELS.includes(initVal) ? initVal : "NA";
      const fSeg = entPermSegment(`fn-${roleId}-${sec.id}-${fn}`, funcLevels[k], `${secLabel} ${fn}`, (lvl) => {
        funcLevels[k] = lvl;
        const allSame = funcs.every((f) => funcLevels[fnKey(sec.id, f)] === lvl);
        if (allSame) secLevels[sec.id] = lvl;
      });
      funcSegs[fn] = fSeg;
      return h("div", { class: "ent__func-row" },
        h("span", { class: "ent__func-name", textContent: fn }),
        fSeg);
    });

    return h("div", { class: "ent__section" },
      h("div", { class: "ent__section-head" },
        h("h4", { class: "ent__section-title", textContent: secLabel }),
        masterSeg),
      h("div", { class: "ent__funcs" }, ...funcEls));
  });

  const saveBtn = SW.btn(SW.t("ent_role_save"), { cls: "btn--primary", run: () => {
    change(box, "enterprise/roles", {
      id: roleId,
      name: role.name,
      sections: secLevels,
      functions: funcLevels,
      overrides: funcLevels,
    }, () => say(box, SW.t("ent_role_saved"), true));
  } });
  const delBtn = role.builtin ? null : SW.btn(SW.t("ent_role_delete"), { cls: "danger", run: () => {
    asking(box, `enterprise/roles/${encodeURIComponent(roleId)}/delete`,
      destroy("ent_role_delete_title", "ent_role_delete_text", "ent_role_delete", { role: role.name }),
      () => ({}), () => say(box, SW.t("ent_role_deleted"), true));
  } });

  return h("div", { class: "ent__role-card" },
    h("div", { class: "ent__role-head" },
      h("h3", { class: "ent__role-name", textContent: role.name }),
      h("div", { class: "ent__actions" }, saveBtn, delBtn)),
    ...sectionRows);
}

function entUsersPanel(data, out) {
  const userBox = boxFor("ent:users");
  const roleBox = boxFor("ent:roles");
  const users = Array.isArray(data.users) ? data.users : [];
  const customRoles = Array.isArray(data.roles) ? data.roles : [];
  const builtinRoles = Object.entries(data.builtin_roles || {}).map(([id, r]) => ({
    id,
    name: (r && r.name) || id,
    builtin: true,
    sections: (r && r.sections) || {},
    functions: (r && (r.functions || r.overrides)) || {},
    permissions: (r && r.permissions) || {},
  }));
  const seenRoleIds = new Set(customRoles.map((r) => r.id || r.name));
  const roles = [...builtinRoles.filter((r) => !seenRoleIds.has(r.id)), ...customRoles];
  const rawSec = data.sections;
  const sections = Array.isArray(rawSec) && rawSec.length
    ? rawSec
    : (rawSec && typeof rawSec === "object" && Object.keys(rawSec).length
      ? Object.entries(rawSec).map(([id, v]) => ({
          id,
          label: (!Array.isArray(v) && v && v.label) || id,
          functions: Array.isArray(v) ? v : ((v && v.functions) || ["view"]),
        }))
      : ENT_DEFAULT_SECTIONS);

  const addUserBtn = SW.btn(SW.t("ent_users_add"), { cls: "btn--primary", icon: "plus",
    run: () => entUserDialog(roles, null, userBox) });

  const usersBody = users.length
    ? h("div", { class: "ent__table-wrap" }, h("table", { class: "table" },
        h("thead", {}, h("tr", {},
          h("th", {}, SW.t("ent_user_col_name")),
          h("th", {}, SW.t("ent_user_col_display")),
          h("th", {}, SW.t("ent_user_col_role")),
          h("th", {}, SW.t("ent_user_col_source")),
          h("th", {}, SW.t("ent_user_col_status")),
          h("th", {}, SW.t("ent_user_col_actions")))),
        h("tbody", {}, users.map((u) => h("tr", {},
          h("td", { class: "mono", textContent: u.username }),
          h("td", { textContent: u.display_name || "—" }),
          h("td", { textContent: u.role || "—" }),
          h("td", { textContent: u.source || "local" }),
          h("td", {}, SW.status(u.active === false ? "off" : "ok", { small: true, text: SW.t(u.active === false ? "ent_user_disabled" : "ent_user_active") })),
          h("td", {}, h("div", { class: "ent__actions" },
            SW.btn(SW.t("ent_user_edit_btn"), { cls: "btn--ghost", run: () => entUserDialog(roles, u, userBox) }),
            (u.source || "local") === "local"
              ? SW.btn(SW.t("ent_user_mfa_code_btn"), { cls: "btn--ghost", run: () => {
                asking(userBox, `enterprise/users/${encodeURIComponent(u.id || u.username)}/mfa-enrol-code`, {
                  title: SW.t("ent_user_mfa_code_title", { user: u.username }),
                  text: SW.t("ent_user_mfa_code_text"),
                  confirm: SW.t("ent_user_mfa_code_btn"),
                }, () => ({}), (r) => say(userBox, SW.t("ent_user_mfa_code_done",
                  { user: u.username, code: r.enrol_code, minutes: Math.round((r.ttl_s || 0) / 60) }), true));
              } })
              : h("span", { class: "muted", textContent: SW.t("ent_user_mfa_idp") }),
            SW.btn(SW.t("ent_user_reset_mfa_btn"), { cls: "btn--ghost", run: () => {
              asking(userBox, `enterprise/users/${encodeURIComponent(u.id || u.username)}/reset-mfa`,
                destroy("ent_user_reset_mfa_title", "ent_user_reset_mfa_text", "ent_user_reset_mfa_btn", { user: u.username }),
                () => ({}), () => say(userBox, SW.t("ent_user_reset_mfa_done"), true));
            } }),
            SW.btn(SW.t("ent_user_delete_btn"), { cls: "danger", run: () => {
              asking(userBox, `enterprise/users/${encodeURIComponent(u.id || u.username)}/delete`,
                destroy("ent_user_delete_title", "ent_user_delete_text", "ent_user_delete_btn", { user: u.username }),
                () => ({}), () => say(userBox, SW.t("ent_user_removed"), true));
            } }))))))))
    : SW.empty({ icon: "devices", title: SW.t("ent_users_empty_title"), text: SW.t("ent_users_empty_text") });

  const addRoleBtn = SW.btn(SW.t("ent_roles_add"), { cls: "btn--primary", icon: "plus", run: () => {
    const nameField = entryField({ label: SW.t("ent_role_name"), name: "name", mono: true }, "ent_role_error_name");
    asking(roleBox, "enterprise/roles", {
      title: SW.t("ent_roles_add"),
      fields: [nameField],
      confirm: SW.t("ent_role_save"),
    }, () => ({ name: nameField._control.value.trim(), sections: {}, functions: {} }), () => say(roleBox, SW.t("ent_role_saved"), true));
  } });

  const rolesBody = roles.length
    ? h("div", { class: "ent__roles" }, roles.map((r) => entRoleCard(r, sections, roleBox)))
    : SW.empty({ icon: "shield", title: SW.t("ent_roles_empty_title"), text: SW.t("ent_roles_empty_text") });

  // Service Accounts (fka_ API keys)
  const saBox = boxFor("ent:sa");
  const saTokenOut = h("div");
  const serviceAccounts = Array.isArray(data.service_accounts) ? data.service_accounts : [];
  const roleOpts = roles.length
    ? roles.map((r) => ({ value: r.id || r.name, label: r.name || r.id }))
    : [{ value: "operator", label: "operator" }, { value: "viewer", label: "viewer" }, { value: "administrator", label: "administrator" }];

  const addSaBtn = SW.btn(SW.t("ent_sa_add"), { cls: "btn--primary", icon: "plus", run: () => {
    const nameF = SW.field({ label: SW.t("ent_sa_field_name"), name: "sa_name", mono: true,
      check: (v) => (v.trim() ? null : SW.t("ent_sa_error_name")) });
    const roleF = SW.field({ label: SW.t("ent_sa_field_role"), name: "sa_role", type: "select",
      value: roleOpts[0].value, options: roleOpts });
    const expF = SW.field({ label: SW.t("ent_sa_field_expires"), name: "sa_expires", type: "number", mono: true, value: "90" });
    const cidrF = SW.field({ label: SW.t("ent_sa_field_cidrs"), name: "sa_cidrs", mono: true, optional: true });
    asking(saBox, "enterprise/service-accounts", {
      title: SW.t("ent_sa_add"),
      fields: [nameF, roleF, expF, cidrF],
      confirm: SW.t("ent_sa_create_btn"),
    }, () => ({
      name: nameF._control.value.trim(),
      role: roleF._control.value,
      expires_days: Number(expF._control.value || 0),
      allowed_cidrs: cidrF._control.value.split(",").map((s) => s.trim()).filter(Boolean),
    }), (r) => {
      if (r && r.token) {
        saTokenOut.replaceChildren(
          h("p", { class: "muted", textContent: SW.t("ent_sa_token_once") }),
          h("pre", { class: "code__text", tabindex: "0", textContent: r.token }));
      }
      say(saBox, SW.t("ent_sa_created"), true);
    });
  } });

  const saBody = serviceAccounts.length
    ? h("div", { class: "ent__table-wrap" }, h("table", { class: "table" },
        h("thead", {}, h("tr", {},
          h("th", {}, SW.t("ent_sa_col_name")),
          h("th", {}, SW.t("ent_sa_col_prefix")),
          h("th", {}, SW.t("ent_sa_col_role")),
          h("th", {}, SW.t("ent_sa_col_expires")),
          h("th", {}, SW.t("ent_sa_col_cidrs")),
          h("th", {}, SW.t("ent_user_col_actions")))),
        h("tbody", {}, serviceAccounts.map((sa) => {
          const cidrs = Array.isArray(sa.allowed_cidrs) ? sa.allowed_cidrs : (Array.isArray(sa.cidr_allowlist) ? sa.cidr_allowlist : []);
          return h("tr", {},
            h("td", { class: "mono", textContent: sa.name || "—" }),
            h("td", { class: "mono", textContent: sa.id || sa.prefix || "—" }),
            h("td", { textContent: sa.role || "—" }),
            h("td", { class: "mono", textContent: sa.expires_at ? entFmtTime(sa.expires_at) : "—" }),
            h("td", { class: "mono", textContent: cidrs.length ? cidrs.join(", ") : "—" }),
            h("td", {}, SW.btn(SW.t("ent_sa_revoke_btn"), { cls: "danger", run: () => {
              asking(saBox, `enterprise/service-accounts/${encodeURIComponent(sa.id)}/revoke`,
                destroy("ent_sa_revoke_title", "ent_sa_revoke_text", "ent_sa_revoke_btn", { name: sa.name || sa.id }),
                () => ({}), () => say(saBox, SW.t("ent_sa_revoked"), true));
            } })));
        }))))
    : SW.empty({ icon: "devices", title: SW.t("ent_sa_empty_title"), text: SW.t("ent_sa_empty_text") });

  out.replaceChildren(
    h("section", { class: "card" },
      h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_users_title")), addUserBtn),
      usersBody,
      userBox),
    h("section", { class: "card" },
      h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_roles_title")), addRoleBtn),
      rolesBody,
      roleBox),
    h("section", { class: "card" },
      h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_sa_title")), addSaBtn),
      saTokenOut,
      saBody,
      saBox));
}

// ----- SSO (LDAP / LDAPS, SAML, OIDC & SCIM) -----
function entGroupRulesEditor(initialRules) {
  const rules = Array.isArray(initialRules)
    ? initialRules.map((r, i) => ({
        group: (r && r.group) || "",
        role: (r && r.role) || "viewer",
        priority: r && r.priority != null ? Number(r.priority) : (i + 1) * 10,
      }))
    : [];
  const listEl = h("div", { class: "ent__rules" });

  const renderRules = () => {
    listEl.replaceChildren(...rules.map((rule, idx) => {
      const grpF = SW.field({ label: SW.t("ent_oidc_rule_group"), name: `rule_grp_${idx}`, mono: true, value: rule.group });
      const roleF = SW.field({ label: SW.t("ent_oidc_rule_role"), name: `rule_role_${idx}`, mono: true, value: rule.role });
      const prioF = SW.field({ label: SW.t("ent_oidc_rule_priority"), name: `rule_prio_${idx}`, type: "number", mono: true, value: String(rule.priority) });
      grpF._control.oninput = () => { rule.group = grpF._control.value; };
      roleF._control.oninput = () => { rule.role = roleF._control.value; };
      prioF._control.oninput = () => { rule.priority = Number(prioF._control.value || 0); };

      const upBtn = SW.btn(SW.t("ent_rule_up"), { cls: "btn--ghost", disabled: idx === 0, run: () => {
        if (idx > 0) { [rules[idx - 1], rules[idx]] = [rules[idx], rules[idx - 1]]; renderRules(); }
      } });
      const downBtn = SW.btn(SW.t("ent_rule_down"), { cls: "btn--ghost", disabled: idx === rules.length - 1, run: () => {
        if (idx < rules.length - 1) { [rules[idx + 1], rules[idx]] = [rules[idx], rules[idx + 1]]; renderRules(); }
      } });
      const rmBtn = SW.btn(SW.t("ent_rule_remove"), { cls: "danger", run: () => {
        rules.splice(idx, 1);
        renderRules();
      } });
      return h("div", { class: "ent__rule-row" },
        grpF, roleF, prioF,
        h("div", { class: "ent__actions" }, upBtn, downBtn, rmBtn));
    }));
  };
  renderRules();

  const addRuleBtn = SW.btn(SW.t("ent_oidc_rule_add"), { cls: "btn--ghost", icon: "plus", run: () => {
    rules.push({ group: "", role: "viewer", priority: (rules.length + 1) * 10 });
    renderRules();
  } });

  return {
    el: h("div", { class: "ent__form" },
      h("div", { class: "ent__role-head" }, h("h3", { class: "ent__section-title", textContent: SW.t("ent_oidc_rules_title") }), addRuleBtn),
      listEl),
    getRules: () => rules.filter((r) => r.group.trim()).map((r) => ({
      group: r.group.trim(),
      role: r.role.trim() || "viewer",
      priority: Number(r.priority || 0),
    })),
  };
}

function entSsoPanel(data, out) {
  const ldapBox = boxFor("ent:ldap");
  const samlBox = boxFor("ent:saml");
  const oidcBox = boxFor("ent:oidc");
  const scimBox = boxFor("ent:scim");
  const ldap = data.ldap || {};
  const saml = data.saml || {};
  const oidc = data.oidc || {};
  const scim = data.scim || {};

  const url = SW.field({ label: SW.t("ent_ldap_host"), name: "url", mono: true, value: ldap.url || "" });
  const starttls = SW.toggle({ label: SW.t("ent_ldap_tls"), checked: !!ldap.starttls });
  const bindDn = SW.field({ label: SW.t("ent_ldap_bind_dn"), name: "bind_dn", mono: true, optional: true, value: ldap.bind_dn || "" });
  const bindPw = SW.field({ label: SW.t("ent_ldap_bind_pw"), name: "bind_password", type: "secret", optional: true });
  const baseDn = SW.field({ label: SW.t("ent_ldap_base_dn"), name: "base_dn", mono: true, value: ldap.base_dn || "" });
  const filter = SW.field({ label: SW.t("ent_ldap_filter"), name: "user_filter", mono: true, optional: true, value: ldap.user_filter || "(uid={username})" });
  const attrGroup = SW.field({ label: SW.t("ent_ldap_attr_group"), name: "group_attr", mono: true, optional: true, value: ldap.group_attr || "memberOf" });
  const defaultRole = SW.field({ label: SW.t("ent_ldap_default_role"), name: "default_role", optional: true, value: ldap.default_role || "viewer" });

  const ldapPayload = () => {
    const body = {
      url: url._control.value.trim(),
      starttls: !!starttls._control.checked,
      bind_dn: bindDn._control.value.trim(),
      base_dn: baseDn._control.value.trim(),
      user_filter: filter._control.value.trim(),
      group_attr: attrGroup._control.value.trim(),
      default_role: defaultRole._control.value.trim(),
      verify_tls: ldap.verify_tls !== false,
    };
    if (bindPw._control.value) body.bind_password = bindPw._control.value;
    return body;
  };

  const ldapSave = SW.btn(SW.t("ent_ldap_save"), { cls: "btn--primary", run: () => {
    change(ldapBox, "enterprise/ldap", ldapPayload(), () => say(ldapBox, SW.t("ent_ldap_saved"), true), [bindPw._control]);
  } });
  // the LDAP server was renamed: its accounts are re-keyed to the directory configured now (F-120)
  const ldapClaim = SW.btn(SW.t("ent_ldap_claim"), { cls: "btn--ghost", run: () => {
    const oldHost = entryField({ label: SW.t("ent_ldap_claim_host"), name: "from_host", mono: true }, "ent_ldap_claim_error");
    asking(ldapBox, "enterprise/ldap/claim", {
      title: SW.t("ent_ldap_claim"),
      text: SW.t("ent_ldap_claim_text"),
      fields: [oldHost],
      confirm: SW.t("ent_ldap_claim_confirm"),
    }, () => ({ from_host: oldHost._control.value.trim() }),
    (r) => say(ldapBox, SW.t("ent_ldap_claimed", { count: String((r && r.claimed || []).length) }), true));
  } });
  // a pass the share guard stopped (many entries look gone): the administrator checked the directory and applies it
  const ldapConfirm = SW.btn(SW.t("ent_ldap_sync_confirm"), { cls: "btn--ghost", run: () => {
    asking(ldapBox, "enterprise/ldap/sync", destroy("ent_ldap_sync_confirm", "ent_ldap_sync_confirm_text",
      "ent_ldap_sync_confirm_btn"), () => ({ confirm: true }),
    (r) => say(ldapBox, SW.t("ent_ldap_sync_done", { checked: String(r.checked || 0), removed: String(r.removed || 0) }), true));
  } });
  const ldapTest = SW.btn(SW.t("ent_ldap_test"), { cls: "btn--ghost", run: () => coded(ldapBox, async () => {
    working(ldapBox, SW.t("common_checking"));
    const r = await api("enterprise/ldap/test", { ...ldapPayload(), code: theCode() });
    say(ldapBox, r.reachable ? SW.t("ent_ldap_test_ok") : SW.t("ent_ldap_test_fail", { reason: r.details || r.error || "" }), !!r.reachable);
  }) });

  const idpEntity = SW.field({ label: SW.t("ent_saml_idp_entity"), name: "idp_entity_id", mono: true, value: saml.idp_entity_id || "" });
  const ssoUrl = SW.field({ label: SW.t("ent_saml_sso_url"), name: "idp_sso_url", mono: true, value: saml.idp_sso_url || "" });
  const certPem = SW.field({ label: SW.t("ent_saml_cert"), name: "idp_cert_pem", type: "textarea", mono: true, optional: true, value: saml.idp_cert_pem || "" });
  const metaXml = SW.field({ label: SW.t("ent_saml_metadata_xml"), name: "metadata_xml", type: "textarea", mono: true, optional: true });

  const samlSave = SW.btn(SW.t("ent_saml_save"), { cls: "btn--primary", run: () => {
    const pem = certPem._control.value.trim();
    change(samlBox, "enterprise/saml", {
      idp_entity_id: idpEntity._control.value.trim(),
      idp_sso_url: ssoUrl._control.value.trim(),
      idp_cert_pem: pem,
      idp_cert: pem,
    }, () => say(samlBox, SW.t("ent_saml_saved"), true));
  } });
  const samlImport = SW.btn(SW.t("ent_saml_import"), { cls: "btn--ghost", run: () => {
    change(samlBox, "enterprise/saml/idp-metadata", { metadata_xml: metaXml._control.value }, () => {
      metaXml._control.value = "";
      say(samlBox, SW.t("ent_saml_imported"), true);
    });
  } });
  const spDownload = h("a", { class: "btn btn--ghost", href: "/auth/saml/metadata.xml", download: "sp-metadata.xml",
    textContent: SW.t("ent_saml_sp_download") });

  // OIDC SSO & Priority Group Rules
  const oidcIssuer = SW.field({ label: SW.t("ent_oidc_issuer_url"), name: "oidc_issuer_url", mono: true, value: oidc.issuer_url || "" });
  const oidcClientId = SW.field({ label: SW.t("ent_oidc_client_id"), name: "oidc_client_id", mono: true, value: oidc.client_id || "" });
  const oidcSecret = SW.field({ label: SW.t("ent_oidc_client_secret"), name: "oidc_client_secret", type: "secret", optional: true });
  const oidcScopes = SW.field({ label: SW.t("ent_oidc_scopes"), name: "oidc_scopes", mono: true, optional: true, value: oidc.scopes || ENT_OIDC_DEFAULT_SCOPES });
  const oidcClaim = SW.field({ label: SW.t("ent_oidc_groups_claim"), name: "oidc_groups_claim", mono: true, optional: true, value: oidc.groups_claim || "groups" });
  const rulesEditor = entGroupRulesEditor(oidc.group_rules || []);

  const oidcSave = SW.btn(SW.t("ent_oidc_save"), { cls: "btn--primary", run: () => {
    const body = {
      issuer_url: oidcIssuer._control.value.trim(),
      client_id: oidcClientId._control.value.trim(),
      scopes: oidcScopes._control.value.trim() || ENT_OIDC_DEFAULT_SCOPES,
      groups_claim: oidcClaim._control.value.trim() || "groups",
      group_rules: rulesEditor.getRules(),
    };
    if (oidcSecret._control.value) body.client_secret = oidcSecret._control.value;
    change(oidcBox, "enterprise/oidc", body, () => say(oidcBox, SW.t("ent_oidc_saved"), true), [oidcSecret._control]);
  } });

  // SCIM 2.0 Provisioning
  const scimToggle = SW.toggle({ label: SW.t("ent_toggle_scim_enabled"), hint: SW.t("ent_toggle_scim_enabled_hint"), checked: !!(scim.enabled ?? (data.toggles && data.toggles.scim_enabled)) });
  const scimTokenOut = h("div");
  const scimSave = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => {
    change(scimBox, "enterprise/scim", { enabled: !!scimToggle._control.checked }, () => say(scimBox, SW.t("ent_scim_saved"), true));
  } });
  const scimGenBtn = SW.btn(SW.t("ent_scim_gen_token"), { cls: "btn--ghost", run: () => {
    asking(scimBox, "enterprise/scim/token", {
      title: SW.t("ent_scim_gen_token"),
      text: SW.t("ent_scim_gen_token_text"),
      confirm: SW.t("ent_scim_gen_token"),
    }, () => ({}), (r) => {
      if (r && r.token) {
        scimTokenOut.replaceChildren(
          h("p", { class: "muted", textContent: SW.t("ent_scim_token_once") }),
          h("pre", { class: "code__text", tabindex: "0", textContent: r.token }));
      }
      say(scimBox, SW.t("ent_scim_token_created"), true);
    });
  } });

  out.replaceChildren(
    h("div", { class: "ent__grid" },
      h("section", { class: "card" },
        h("h2", {}, SW.t("ent_ldap_title")),
        h("div", { class: "ent__form" }, url, starttls, bindDn, bindPw, baseDn, filter, attrGroup, defaultRole),
        h("div", { class: "ent__actions" }, ldapSave, ldapTest, ldapClaim, ldapConfirm),
        ldapBox),
      h("section", { class: "card" },
        h("h2", {}, SW.t("ent_saml_title")),
        h("div", { class: "ent__form" }, idpEntity, ssoUrl, certPem, metaXml),
        h("div", { class: "ent__actions" }, samlSave, samlImport, spDownload),
        samlBox)),
    h("section", { class: "card" },
      h("h2", {}, SW.t("ent_oidc_title")),
      h("div", { class: "ent__form" }, oidcIssuer, oidcClientId, oidcSecret, oidcScopes, oidcClaim, rulesEditor.el),
      h("div", { class: "ent__actions" }, oidcSave),
      oidcBox),
    h("section", { class: "card" },
      h("h2", {}, SW.t("ent_scim_title")),
      h("div", { class: "ent__form" }, scimToggle),
      h("div", { class: "ent__actions" }, scimSave, scimGenBtn),
      scimTokenOut,
      scimBox));
}

// ----- Certificates -----
function entCertsPanel(data, out) {
  const certBox = boxFor("ent:certs");
  const caBox = boxFor("ent:ca");
  const c = data.cert || {};

  const kvRow = (key, val) => h("div", { class: "kv__row" },
    h("dt", { class: "kv__key", textContent: SW.t(key) }),
    h("dd", { class: "kv__value mono", textContent: val || "—" }));

  const csrOut = h("div");
  const renewBtn = SW.btn(SW.t("ent_cert_renew"), { cls: "btn--primary", run: () => {
    asking(certBox, "enterprise/certs/renew", {
      title: SW.t("ent_cert_renew_title"),
      text: SW.t("ent_cert_renew_text"),
      confirm: SW.t("ent_cert_renew"),
    }, () => ({}), () => say(certBox, SW.t("ent_cert_renewed"), true));
  } });

  const csrBtn = SW.btn(SW.t("ent_cert_csr_btn"), { cls: "btn--ghost", run: () => {
    const cn = SW.field({ label: SW.t("ent_cert_csr_cn"), name: "cn", mono: true, value: (S && S.server_name) || "" });
    const org = SW.field({ label: SW.t("ent_cert_csr_org"), name: "org", optional: true });
    const sans = SW.field({ label: SW.t("ent_cert_csr_sans"), name: "sans", mono: true, optional: true });
    asking(certBox, "enterprise/certs/csr", {
      title: SW.t("ent_cert_csr_btn"),
      fields: [cn, org, sans],
      confirm: SW.t("ent_cert_csr_btn"),
    }, () => ({
      cn: cn._control.value.trim(),
      org: org._control.value.trim(),
      sans: sans._control.value.split(",").map((s) => s.trim()).filter(Boolean),
    }), (r) => {
      if (r && r.csr) {
        csrOut.replaceChildren(
          h("h3", { textContent: SW.t("ent_cert_csr_out") }),
          h("pre", { class: "code__text", tabindex: "0", textContent: r.csr }));
      }
    });
  } });

  const upCert = SW.field({ label: SW.t("ent_cert_upload_pem"), name: "cert", type: "textarea", mono: true });
  const upKey = SW.field({ label: SW.t("ent_cert_upload_key"), name: "key", type: "textarea", mono: true, optional: true });
  const upBtn = SW.btn(SW.t("ent_cert_upload_btn"), { cls: "btn--primary", run: () => {
    change(certBox, "enterprise/certs/upload", {
      cert: upCert._control.value,
      key: upKey._control.value,
      chain: "",
    }, () => say(certBox, SW.t("ent_cert_uploaded"), true), [upCert._control, upKey._control]);
  } });

  const caStatus = data.ca_installed ? pill(true, SW.t("ent_user_active"), SW.t("ent_user_disabled")) : null;
  const caPem = SW.field({ label: SW.t("ent_cert_ca_pem"), name: "ca_pem", type: "textarea", mono: true, value: "" });
  const caBtn = SW.btn(SW.t("ent_cert_ca_save"), { cls: "btn--primary", run: () => {
    change(caBox, "enterprise/certs/ca", { ca_pem: caPem._control.value }, (r) => say(caBox,
      r && r.ldap_bind_password_cleared ? SW.t("ent_cert_ca_saved_ldap_pw_cleared") : SW.t("ent_cert_ca_saved"), true));
  } });

  // ACME Auto-Renewal
  const acmeBox = boxFor("ent:acme");
  const acme = data.acme || {};
  const acmeDir = SW.field({ label: SW.t("ent_acme_dir_url"), name: "acme_dir_url", mono: true,
    value: acme.directory_url || "https://acme-v02.api.letsencrypt.org/directory" });
  const acmeEmail = SW.field({ label: SW.t("ent_acme_email"), name: "acme_email", mono: true, optional: true, value: acme.email || "" });
  const acmeDomains = SW.field({ label: SW.t("ent_acme_domains"), name: "acme_domains", mono: true, optional: true,
    value: Array.isArray(acme.domains) ? acme.domains.join(", ") : (acme.domains || "") });
  const acmeSave = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => {
    change(acmeBox, "enterprise/acme", {
      directory_url: acmeDir._control.value.trim(),
      email: acmeEmail._control.value.trim(),
      domains: acmeDomains._control.value.split(",").map((s) => s.trim()).filter(Boolean),
    }, () => say(acmeBox, SW.t("ent_acme_saved"), true));
  } });
  const acmeRenew = SW.btn(SW.t("ent_acme_renew_now"), { cls: "btn--ghost", run: () => {
    asking(acmeBox, "enterprise/acme/renew", {
      title: SW.t("ent_acme_renew_now"),
      text: SW.t("ent_acme_renew_text"),
      confirm: SW.t("ent_acme_renew_now"),
    }, () => ({}), () => say(acmeBox, SW.t("ent_acme_renewed"), true));
  } });

  // Network Posture (Trusted Proxies & Admin IP Allowlist)
  const netBox = boxFor("ent:network");
  const net = data.network || {};
  const trustedProxies = SW.field({ label: SW.t("ent_net_trusted_proxies"), name: "trusted_proxies", mono: true, optional: true,
    value: Array.isArray(net.trusted_proxies) ? net.trusted_proxies.join(", ") : (net.trusted_proxies || "") });
  const adminAllowlist = SW.field({ label: SW.t("ent_net_admin_allowlist"), name: "admin_allowlist", mono: true, optional: true,
    value: Array.isArray(net.admin_allowlist) ? net.admin_allowlist.join(", ") : (net.admin_allowlist || "") });
  const netSave = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => {
    change(netBox, "enterprise/network", {
      trusted_proxies: trustedProxies._control.value.split(",").map((s) => s.trim()).filter(Boolean),
      admin_allowlist: adminAllowlist._control.value.split(",").map((s) => s.trim()).filter(Boolean),
    }, () => say(netBox, SW.t("ent_net_saved"), true));
  } });

  out.replaceChildren(
    h("section", { class: "card" },
      h("h2", {}, SW.t("ent_certs_title")),
      h("dl", { class: "kv" },
        kvRow("ent_cert_subject", c.subject),
        kvRow("ent_cert_issuer", c.issuer),
        kvRow("ent_cert_valid_from", entFmtTime(c.not_before || c.valid_from)),
        kvRow("ent_cert_valid_to", entFmtTime(c.not_after || c.valid_to)),
        kvRow("ent_cert_fingerprint", c.sha256_fingerprint || c.fingerprint),
        kvRow("ent_cert_sans", Array.isArray(c.sans) ? c.sans.join(", ") : c.sans)),
      h("div", { class: "ent__actions" }, renewBtn, csrBtn),
      csrOut,
      certBox),
    h("div", { class: "ent__grid" },
      h("section", { class: "card" },
        h("h2", {}, SW.t("ent_cert_upload_title")),
        h("div", { class: "ent__form" }, upCert, upKey),
        h("div", { class: "ent__actions" }, upBtn)),
      h("section", { class: "card" },
        h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_cert_ca_title")), caStatus),
        h("div", { class: "ent__form" }, caPem),
        h("div", { class: "ent__actions" }, caBtn),
        caBox)),
    h("div", { class: "ent__grid" },
      h("section", { class: "card" },
        h("h2", {}, SW.t("ent_acme_title")),
        h("div", { class: "ent__form" }, acmeDir, acmeEmail, acmeDomains),
        h("div", { class: "ent__actions" }, acmeSave, acmeRenew),
        acmeBox),
      h("section", { class: "card" },
        h("h2", {}, SW.t("ent_net_title")),
        h("div", { class: "ent__form" }, trustedProxies, adminAllowlist),
        h("div", { class: "ent__actions" }, netSave),
        netBox)));
}

// ----- User Activity -----
function entActivityPanel(data, out, reload) {
  const box = boxFor("ent:activity");
  const entries = Array.isArray(data.events) ? data.events : [];
  const actorName = (row) => (row.actor && (row.actor.username || row.actor.id || row.actor)) || row.user || "";
  const users = Array.isArray(data.users)
    ? data.users
    : [...new Set(entries.map(actorName).filter(Boolean))];
  const categories = Array.isArray(data.categories)
    ? data.categories
    : [...new Set(entries.map((r) => (r.kind || r.action || "").split(".")[0]).filter(Boolean))];

  const userSel = SW.field({
    label: SW.t("ent_act_filter_user"),
    name: "filter_user",
    type: "select",
    value: entActFilters.user,
    options: [{ value: "", label: SW.t("ent_act_filter_all") }, ...users.map((u) => ({ value: u, label: u }))],
  });
  const catSel = SW.field({
    label: SW.t("ent_act_filter_action"),
    name: "filter_category",
    type: "select",
    value: entActFilters.category,
    options: [{ value: "", label: SW.t("ent_act_filter_all") }, ...categories.map((c) => ({ value: c, label: c }))],
  });
  userSel._control.addEventListener("change", () => { entActFilters.user = userSel._control.value; reload(); });
  catSel._control.addEventListener("change", () => { entActFilters.category = catSel._control.value; reload(); });

  const qs = new URLSearchParams();
  if (entActFilters.category) qs.set("category", entActFilters.category);
  if (entActFilters.user) qs.set("user", entActFilters.user);
  const csvUrl = "/setup/api/export/enterprise_activity.csv" + (qs.toString() ? "?" + qs.toString() : "");
  const csvBtn = h("a", { class: "btn btn--ghost", href: csvUrl, download: "enterprise-activity.csv", textContent: SW.t("ent_act_csv") });

  const table = entries.length
    ? h("div", { class: "ent__table-wrap" }, h("table", { class: "table" },
        h("thead", {}, h("tr", {},
          h("th", {}, SW.t("ent_act_col_when")),
          h("th", {}, SW.t("ent_act_col_user")),
          h("th", {}, SW.t("ent_act_col_action")),
          h("th", {}, SW.t("ent_act_col_detail")),
          h("th", {}, SW.t("ent_act_col_ip")))),
        h("tbody", {}, entries.map((row) => h("tr", {},
          h("td", { class: "mono", textContent: entFmtTime(row.at || row.ts || row.when) }),
          h("td", { class: "mono", textContent: actorName(row) || "—" }),
          h("td", { textContent: row.kind || row.action || "—" }),
          h("td", { textContent: row.title || row.text || row.summary || row.detail || "—" }),
          h("td", { class: "mono", textContent: row.ip || (row.data && row.data.ip) || "—" }))))))
    : SW.empty({ icon: "logs", title: SW.t("ent_act_empty_title"), text: SW.t("ent_act_empty_text") });

  // SIEM Forwarding
  const siemBox = boxFor("ent:siem");
  const siem = data.siem || {};
  const syslogHost = SW.field({ label: SW.t("ent_siem_syslog_host"), name: "syslog_host", mono: true, optional: true, value: siem.syslog_host || "" });
  const syslogPort = SW.field({ label: SW.t("ent_siem_syslog_port"), name: "syslog_port", type: "number", mono: true, value: String(siem.syslog_port ?? 6514) });
  const syslogTls = SW.toggle({ label: SW.t("ent_siem_syslog_tls"), checked: siem.syslog_tls !== false });
  const webhookUrl = SW.field({ label: SW.t("ent_siem_webhook_url"), name: "webhook_url", mono: true, optional: true, value: siem.webhook_url || "" });
  const webhookSecret = SW.field({ label: SW.t("ent_siem_webhook_secret"), name: "webhook_secret", type: "secret", optional: true });
  const siemFormat = SW.field({
    label: SW.t("ent_siem_format"),
    name: "siem_format",
    type: "select",
    value: siem.format === "cef" ? "cef" : "json",
    options: [
      { value: "json", label: SW.t("ent_siem_format_json") },
      { value: "cef", label: SW.t("ent_siem_format_cef") },
    ],
  });
  const retentionDays = SW.field({ label: SW.t("ent_siem_retention_days"), name: "retention_days", type: "number", mono: true, value: String(siem.retention_days ?? 0) });

  const siemPayload = () => {
    const body = {
      syslog_host: syslogHost._control.value.trim(),
      syslog_port: Number(syslogPort._control.value || 6514),
      syslog_tls: !!syslogTls._control.checked,
      webhook_url: webhookUrl._control.value.trim(),
      format: siemFormat._control.value,
      retention_days: Number(retentionDays._control.value || 0),
    };
    if (webhookSecret._control.value) body.webhook_secret = webhookSecret._control.value;
    return body;
  };

  const siemSave = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => {
    change(siemBox, "enterprise/siem", siemPayload(), () => say(siemBox, SW.t("ent_siem_saved"), true), [webhookSecret._control]);
  } });
  const siemTest = SW.btn(SW.t("ent_siem_test_btn"), { cls: "btn--ghost", run: () => coded(siemBox, async () => {
    working(siemBox, SW.t("common_checking"));
    const r = await api("enterprise/siem/test", { ...siemPayload(), code: theCode() });
    say(siemBox, r.ok || r.delivered ? SW.t("ent_siem_test_ok") : SW.t("ent_siem_test_fail", { reason: r.error || r.details || "" }), !!(r.ok || r.delivered));
  }) });

  out.replaceChildren(
    h("section", { class: "card" },
      h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_act_title")), csvBtn),
      h("div", { class: "ent__filters" }, userSel, catSel),
      table,
      box),
    h("section", { class: "card" },
      h("h2", {}, SW.t("ent_siem_title")),
      h("div", { class: "ent__form" }, syslogHost, syslogPort, syslogTls, webhookUrl, webhookSecret, siemFormat, retentionDays),
      h("div", { class: "ent__actions" }, siemSave, siemTest),
      siemBox));
}

// ----- Main Enterprise tab -----
function enterpriseTab() {
  entSubTab = entSubTabFromHash();
  const nav = SW.segmented({
    legend: SW.t("ent_subtab_legend"),
    legendSr: true,
    cls: "ent__nav",
    name: "ent-subtab",
    value: entSubTab,
    options: [
      { value: "overview", label: SW.t("ent_tab_overview") },
      { value: "users", label: SW.t("ent_tab_users") },
      { value: "sso", label: SW.t("ent_tab_sso") },
      { value: "certs", label: SW.t("ent_tab_certs") },
      { value: "activity", label: SW.t("ent_tab_activity") },
    ],
  });
  const body = h("div", { class: "ent__panel" });
  let lockedOut = false;
  let lastOpen = !!(SW.lock && SW.lock.state !== "locked");
  let loadGen = 0;

  const runRead = (read, show) => {
    const gen = ++loadGen;
    const startedOpen = !!(SW.lock && SW.lock.state !== "locked");
    return later(
      readRegion(body, "enterprise", read, (d) => {
        if (!body.isConnected || gen !== loadGen) return;
        if (d && d.counts_locked) lockedOut = true;
        return show(d);
      }, () => !body.isConnected || gen !== loadGen).catch((e) => {
        if (!body.isConnected || gen !== loadGen) return;
        if (e && e.locked) {
          lockedOut = true;
          lastOpen = false;
          if (startedOpen) SW.setLock("locked");
          body.replaceChildren(lockNote("lock_hidden_note"));
          return;
        }
        throw e;
      }),
    );
  };

  const loadSubTab = () => {
    lockedOut = false;
    if (entSubTab === "overview") {
      return runRead(() => api("enterprise/overview"), (d) => entOverviewPanel(d, body));
    }
    if (entSubTab === "users") {
      return runRead(async () => {
        const u = await api("enterprise/users");
        const [r, sa] = await Promise.all([
          api("enterprise/roles"),
          api("enterprise/service-accounts").catch((e) => {
            if (e && (e.locked || e.status === 503)) throw e;
            return { accounts: [] };
          }),
        ]);
        return {
          users: u.users || [],
          roles: r.roles || [],
          builtin_roles: r.builtin_roles || {},
          sections: r.sections || {},
          service_accounts: sa.accounts || sa.service_accounts || [],
        };
      }, (d) => entUsersPanel(d, body));
    }
    if (entSubTab === "sso") {
      return runRead(() => api("enterprise/sso"), (d) => entSsoPanel(d, body));
    }
    if (entSubTab === "certs") {
      return runRead(async () => {
        const c = await api("enterprise/certs");
        const net = await api("enterprise/network").catch((e) => {
          if (e && (e.locked || e.status === 503)) throw e;
          return {};
        });
        return { ...c, network: c.network || net.network || net };
      }, (d) => entCertsPanel(d, body));
    }
    const qs = new URLSearchParams();
    if (entActFilters.category) qs.set("category", entActFilters.category);
    if (entActFilters.user) qs.set("user", entActFilters.user);
    const path = "enterprise/activity" + (qs.toString() ? "?" + qs.toString() : "");
    return runRead(async () => {
      const act = await api(path);
      const siem = await api("enterprise/siem").catch((e) => {
        if (e && (e.locked || e.status === 503)) throw e;
        return {};
      });
      return { ...act, siem: act.siem || siem.siem || siem };
    }, (d) => entActivityPanel(d, body, loadSubTab));
  };

  const onLock = () => {
    if (!body.isConnected) {
      document.removeEventListener("sw:lock", onLock);
      return;
    }
    const open = !!(SW.lock && SW.lock.state !== "locked");
    if (open === lastOpen && !(lockedOut && open)) return;
    lastOpen = open;
    if (!open) {
      lockedOut = true;
      loadGen++;
      body._loaded = false;
      body.replaceChildren();
      loadSubTab();
      return;
    }
    lockedOut = false;
    body._loaded = false;
    loadSubTab();
  };
  document.addEventListener("sw:lock", onLock);

  nav.addEventListener("change", (e) => {
    if (e.target && e.target.name === "ent-subtab") {
      entSubTab = e.target.value;
      history.replaceState(null, "", "#enterprise/" + entSubTab);
      loadSubTab();
    }
  });

  loadSubTab();
  return h("div", { class: "ent" }, nav, body);
}
