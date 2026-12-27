// The Enterprise section: overview, toggles, policy, my security, and sub-tab routing.
import { h, api, S, say, working, needCode, theCode, lockNote, boxFor } from "./setup_core.js";
import { later, readRegion } from "./setup_regions.js";
import { asking, entryField } from "./setup_form_kit.js";
import { loadTrust } from "./setup_trust.js";
import { entAuthErrorText, entFmtTime, entStepUpDialog, enterpriseSignInCard, buildPasskeysSection } from "./setup_enterprise_auth.js";
import { entUsersPanel } from "./setup_enterprise_users.js";
import { entSsoPanel, entCertsPanel, entActivityPanel } from "./setup_enterprise_sso.js";

export { entStepUpDialog, enterpriseSignInCard };

const SW = globalThis.SW;     // the page's shared widget and text helpers
const ENT_TOGGLES = [     // the Enterprise switches listed on the overview, in display order
  "multiuser_login", "setup_code_fallback", "rbac", "local_accounts", "ldap_sso", "saml_sso",
  "activity_audit", "cert_management", "allow_legacy_device_tokens", "mfa_enabled",
  "mfa_require_admins", "mfa_require_all_local", "require_phishing_resistant_admins",
  "require_phishing_resistant_all_local", "siem_forwarding", "oidc_sso",
  "scim_enabled", "acme_enabled", "mtls_enabled",
];

let entSubTab = "overview";     // the Enterprise sub-tab shown (overview, users, sso, certs, activity)
const entActFilters = { user: "", category: "" };     // the activity list's user and category filters, kept between visits
const entSubTabFromHash = () => {
  const part = location.hash.slice(1).split("/")[1] || "";
  return ["overview", "users", "sso", "certs", "activity"].includes(part) ? part : entSubTab;
};

function entNumField(labelKey, name, val, min = 0) {
  return SW.field({
    label: SW.t(labelKey), name, type: "number", mono: true, value: val != null ? String(val) : "0",
    check: (v) => { const n = Number(v); return Number.isInteger(n) && n >= min ? null : SW.t("ent_policy_error_int", { min }); },
  });
}

function entDatabaseCard(db) {
  if (!db || typeof db !== "object") return null;
  const kvRow = (key, val) => h("div", { class: "kv__row" }, h("dt", { class: "kv__key", textContent: SW.t(key) }),
    h("dd", { class: "kv__value mono", textContent: val != null && val !== "" ? String(val) : "—" }));
  const modeLabel = db.mode === "remote" ? SW.t("ent_db_panel_mode_remote") : SW.t("ent_db_panel_mode_local");
  const statusLine = db.connected ? SW.t("ent_db_check_ok", {
    major: db.pg_major != null ? String(db.pg_major) : "—", schema: db.schema_version != null ? String(db.schema_version) : "—",
    used: db.pool_used != null ? String(db.pool_used) : "0", max: db.pool_max != null ? String(db.pool_max) : "0",
  }) : SW.t("ent_db_unavailable_banner");
  let drillVal = "—";
  if (db.last_drill && typeof db.last_drill === "object") {
    drillVal = db.last_drill.ok ? SW.t("ent_db_check_drill_ok", { at: entFmtTime(db.last_drill.at) })
      : SW.t("ent_db_check_drill_failed", { failures: String(db.last_drill.failures_in_a_row ?? 1), reason: String(db.last_drill.reason || "—") });
  } else if (typeof db.last_drill === "string" && db.last_drill) drillVal = entFmtTime(db.last_drill);
  const banners = [];
  if (!db.connected) banners.push(h("div", { class: "banner banner--bad banner--inline", role: "status" }, h("p", { class: "banner__text", textContent: SW.t("ent_db_unavailable_banner") })));
  if (db.break_glass) banners.push(h("div", { class: "banner banner--warn banner--inline", role: "status" }, h("p", { class: "banner__text", textContent: SW.t("ent_db_check_break_glass") })));
  if (db.restore_incomplete) banners.push(h("div", { class: "banner banner--bad banner--inline", role: "status" }, h("p", { class: "banner__text", textContent: SW.t("ent_db_check_restore_incomplete", { step: String(db.restore_incomplete) }) })));
  if (Array.isArray(db.roles_missing) && db.roles_missing.length) banners.push(h("div", { class: "banner banner--info banner--inline", role: "status" }, h("p", { class: "banner__text", textContent: SW.t("ent_db_check_roles_missing") })));
  return h("section", { class: "card" },
    h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_db_panel_title")), SW.status(db.connected ? "ok" : "bad", { small: true, text: modeLabel })),
    ...banners, h("p", { class: "muted", textContent: statusLine }),
    h("dl", { class: "kv" }, kvRow("ent_db_panel_schema", db.schema_version != null ? String(db.schema_version) : "—"),
      kvRow("ent_db_panel_last_drill", drillVal), kvRow("ent_db_panel_spool", String(db.spool_backlog ?? 0))));
}

function buildMfaSection(mfaBox, enrolled = null) {     // `enrolled`: set on the set-up-first card, told of the confirm
  const mfaPreview = h("div", { class: "ent__form" });
  let qrBlobUrl = null;
  const clearQrUrl = () => { if (qrBlobUrl) { URL.revokeObjectURL(qrBlobUrl); qrBlobUrl = null; } };
  const me = (S && typeof S.enterprise_user === "object" && S.enterprise_user) || null;
  const ssoAccount = !!(me && me.source && me.source !== "local");
  const enrollBtn = SW.btn(SW.t("ent_mfa_enroll_btn"), { cls: "btn--primary", run: async () => {
    let payload = {};
    if (!(me && me.mfa_enabled)) {
      const codeField = entryField({ label: SW.t("ent_mfa_enrol_code"), name: "enrol_code", mono: true }, "ent_mfa_enrol_code_text");
      const enrolCode = await SW.ask({ kind: "entry", title: SW.t("ent_mfa_enroll_btn"), text: SW.t("ent_mfa_enrol_code_text"),
        fields: [codeField], confirm: SW.t("ent_mfa_enroll_btn"), run: async () => codeField._control.value.trim() });
      if (!enrolCode) return;
      payload = { enrol_code: enrolCode };
    } else {
      const codeField = entryField({ label: SW.t("ent_mfa_confirm_code"), name: "current_code", mono: true }, "ent_mfa_current_code_text");
      const currentCode = await SW.ask({ kind: "entry", title: SW.t("ent_mfa_enroll_btn"), text: SW.t("ent_mfa_current_code_text"),
        fields: [codeField], confirm: SW.t("ent_mfa_enroll_btn"), run: async () => codeField._control.value.trim() });
      if (!currentCode) return;
      payload = { current_code: currentCode };
    }
    SW.busy(enrollBtn, SW.t("common_working"));
    try {
      const r = await api("auth/mfa/enroll", payload);
      clearQrUrl();
      const qrKids = [];
      if (r.qr_svg) { qrBlobUrl = URL.createObjectURL(new Blob([r.qr_svg], { type: "image/svg+xml" })); qrKids.push(h("img", { class: "ent__qr-img", src: qrBlobUrl, alt: SW.t("ent_mfa_qr_alt") })); }
      const secretBox = h("div", { class: "ent__form" }, r.secret ? h("div", {}, h("span", { class: "muted", textContent: SW.t("ent_mfa_secret_label") }), h("pre", { class: "code__text", textContent: r.secret })) : null);
      const codes = Array.isArray(r.recovery_codes) ? r.recovery_codes : [];
      const codesEl = codes.length ? h("div", {}, h("p", { class: "muted", textContent: SW.t("ent_mfa_recovery_label") }), h("ul", { class: "ent__recovery-list" }, codes.map((c) => h("li", { class: "ent__recovery-item", textContent: c })))) : null;
      const totpCode = SW.field({ label: SW.t("ent_mfa_confirm_code"), name: "mfa_code", mono: true });
      const confirmBtn = SW.btn(SW.t("ent_mfa_confirm_btn"), { cls: "btn--primary", run: async () => {
        SW.busy(confirmBtn, SW.t("common_working"));
        try {
          const conf = await api("auth/mfa/confirm", { code: totpCode._control.value.trim() });
          clearQrUrl();
          const confCodes = Array.isArray(conf && conf.recovery_codes) && conf.recovery_codes.length ? conf.recovery_codes : codes;     // the confirm reply has none by design: keep the ones the enrol step gave, shown once
          mfaPreview.replaceChildren(...(confCodes.length ? [h("div", {}, h("p", { class: "muted", textContent: SW.t("ent_mfa_recovery_label") }), h("ul", { class: "ent__recovery-list" }, confCodes.map((c) => h("li", { class: "ent__recovery-item", textContent: c }))))] : []));
          say(mfaBox, SW.t("ent_mfa_confirmed"), true);
          if (enrolled) enrolled();
        } catch (err) { say(mfaBox, entAuthErrorText(err), false); } finally { SW.idle(confirmBtn); }
      } });
      mfaPreview.replaceChildren(h("div", { class: "ent__qr-wrap" }, ...qrKids, secretBox), codesEl, totpCode, h("div", { class: "ent__actions" }, confirmBtn));
      say(mfaBox, SW.t("ent_mfa_enrolled_hint"), true);
    } catch (err) { say(mfaBox, entAuthErrorText(err), false); } finally { SW.idle(enrollBtn); }
  } });
  const disableMfaBtn = SW.btn(SW.t("ent_mfa_disable_btn"), { cls: "danger", run: async () => {
    const codeField = SW.field({ label: SW.t("ent_mfa_confirm_code"), name: "mfa_disable_code", mono: true, optional: true });
    const pwField = SW.field({ label: SW.t("ent_signin_password"), name: "password", type: "secret", optional: true });
    const outRes = await SW.ask({ title: SW.t("ent_mfa_disable_title"), text: SW.t("ent_mfa_disable_text"), fields: [pwField, codeField], confirm: SW.t("ent_mfa_disable_btn"),
      run: async (_v, { result }) => {
        const payload = {}, c = codeField._control.value.trim(), p = pwField._control.value;
        if (c) payload.code = c;
        if (p) payload.password = p;
        try { return await api("auth/mfa/disable", payload); } catch (e) { SW.result(result, "bad", e.message); return false; }
      } });
    if (outRes) { clearQrUrl(); mfaPreview.replaceChildren(); say(mfaBox, SW.t("ent_mfa_disabled"), true); }
  } });
  return h("section", { class: "card" }, h("h2", {}, SW.t("ent_my_mfa_title")),
    ssoAccount ? h("p", { class: "muted", textContent: SW.t("ent_mfa_idp_handled") }) : h("div", { class: "ent__actions" }, enrollBtn, enrolled ? null : disableMfaBtn), mfaPreview, mfaBox);
}

function buildPwSection(pwBox, changed = null) {     // `changed`: set on the change-first card, told of the change
  const curPw = SW.field({ label: SW.t("ent_pw_current"), name: "current_password", type: "secret" });
  const newPw = SW.field({ label: SW.t("ent_pw_new"), name: "new_password", type: "secret" });
  const confPw = SW.field({ label: SW.t("ent_pw_confirm"), name: "confirm_password", type: "secret" });
  const changePwBtn = SW.btn(SW.t("ent_pw_change_btn"), { cls: "btn--primary", run: async () => {
    if (!curPw._control.value || !newPw._control.value) { say(pwBox, SW.t("ent_pw_error_empty"), false); return; }
    if (newPw._control.value !== confPw._control.value) { say(pwBox, SW.t("ent_pw_error_mismatch"), false); return; }
    SW.busy(changePwBtn, SW.t("common_working"));
    try {
      await api("auth/change-password", { current_password: curPw._control.value, new_password: newPw._control.value });
      curPw._control.value = newPw._control.value = confPw._control.value = "";
      say(pwBox, SW.t("ent_pw_changed"), true);
      if (changed) changed();
    } catch (err) { say(pwBox, err.message, false); } finally { SW.idle(changePwBtn); }
  } });
  return h("section", { class: "card" }, h("h2", {}, SW.t("ent_my_pw_title")), h("div", { class: "ent__form" }, curPw, newPw, confPw), h("div", { class: "ent__actions" }, changePwBtn), pwBox);
}

function entOverviewPanel(data, out) {
  const box = boxFor("ent:toggles"), polBox = boxFor("ent:policy"), waBox = boxFor("ent:webauthn");
  const mfaBox = boxFor("ent:mfa"), passkeyBox = boxFor("ent:passkey"), pwBox = boxFor("ent:pw");
  const toggles = data.toggles || {}, policy = data.policy || {}, sessionsPol = policy.sessions || {}, pwPol = policy.password || {}, devPol = policy.devices || {}, waPol = policy.webauthn || {};
  const switches = {};
  const toggleEls = ENT_TOGGLES.map((key) => { const t = SW.toggle({ label: SW.t("ent_toggle_" + key), hint: SW.t("ent_toggle_" + key + "_hint"), checked: !!toggles[key] }); t._control.name = key; switches[key] = t; return t; });
  const adminsLocalOnly = SW.toggle({ label: SW.t("ent_policy_admins_local_only"), hint: SW.t("ent_policy_admins_local_only_help"), checked: !!(toggles.admins_local_only ?? policy.admins_local_only) });
  adminsLocalOnly._control.name = "admins_local_only"; switches.admins_local_only = adminsLocalOnly; toggleEls.push(adminsLocalOnly);
  const collectToggles = () => { const next = {}; for (const key of ENT_TOGGLES) next[key] = !!switches[key]._control.checked; next.admins_local_only = !!adminsLocalOnly._control.checked; return next; };
  const clientAbsS = entNumField("ent_pol_client_abs_s", "client_abs_s", sessionsPol.client_abs_s ?? 7776000, 60);
  const maxSessions = entNumField("ent_pol_max_sessions", "max_sessions_per_user", sessionsPol.max_sessions_per_user ?? 10, 1);
  const historyCount = entNumField("ent_pol_history_count", "history_count", pwPol.history_count ?? 5, 0);
  const checkCommon = SW.toggle({ label: SW.t("ent_pol_check_common"), checked: pwPol.check_common !== false });
  const maxAgeDays = entNumField("ent_pol_max_age_days", "max_age_days", pwPol.max_age_days ?? 0, 0);
  const ipRateMax = entNumField("ent_pol_ip_rate_max", "ip_rate_max", pwPol.ip_rate_max ?? 20, 1);
  const ipRateWin = entNumField("ent_pol_ip_rate_window_s", "ip_rate_window_s", pwPol.ip_rate_window_s ?? 300, 1);
  const legacyIds = Object.keys((data.rbac && data.rbac.builtin_roles) || {}), curLegacy = devPol.legacy_role || "sync";
  if (!legacyIds.includes(curLegacy)) legacyIds.push(curLegacy);
  const legacyRole = SW.field({ label: SW.t("ent_pol_legacy_role"), hint: SW.t("ent_pol_legacy_role_hint"), name: "legacy_role", type: "select", value: curLegacy, options: legacyIds.map((id) => ({ value: id, label: id })) });
  const waRpId = SW.field({ label: SW.t("ent_passkey_pol_rp_id"), hint: SW.t("ent_passkey_pol_rp_id_hint"), name: "webauthn_rp_id", mono: true, optional: true, value: waPol.rp_id || "" });
  const waRpName = SW.field({ label: SW.t("ent_passkey_pol_rp_name"), name: "webauthn_rp_name", optional: true, value: waPol.rp_name || "Spoolwarden" });
  const waOrigins = SW.field({ label: SW.t("ent_passkey_pol_allowed_origins"), hint: SW.t("ent_passkey_pol_allowed_origins_hint"), name: "webauthn_allowed_origins", type: "textarea", mono: true, optional: true, value: Array.isArray(waPol.allowed_origins) ? waPol.allowed_origins.join("\n") : (waPol.allowed_origins || "") });
  const waUv = SW.field({ label: SW.t("ent_passkey_pol_uv"), name: "webauthn_user_verification", type: "select", value: waPol.user_verification || "preferred",
    options: [
      { value: "required", label: SW.t("ent_passkey_pol_uv_required") },
      { value: "preferred", label: SW.t("ent_passkey_pol_uv_preferred") },
    ] });
  const waAttachment = SW.field({ label: SW.t("ent_passkey_pol_attachment"), name: "webauthn_attachment", type: "select", value: waPol.attachment || "any",
    options: [
      { value: "any", label: SW.t("ent_passkey_pol_attachment_any") },
      { value: "platform", label: SW.t("ent_passkey_pol_attachment_platform") },
      { value: "cross-platform", label: SW.t("ent_passkey_pol_attachment_cross") },
    ] });
  const waAllowSynced = SW.toggle({ label: SW.t("ent_passkey_pol_allow_synced"), hint: SW.t("ent_passkey_pol_allow_synced_hint"), checked: waPol.allow_synced !== false });
  const waAllowPasswordless = SW.toggle({ label: SW.t("ent_passkey_pol_allow_passwordless"), hint: SW.t("ent_passkey_pol_allow_passwordless_hint"), checked: waPol.allow_passwordless !== false });
  const waDeviceBoundRoles = SW.field({ label: SW.t("ent_passkey_pol_device_bound_roles"), hint: SW.t("ent_passkey_pol_device_bound_roles_hint"), name: "webauthn_device_bound_roles", mono: true, optional: true, value: Array.isArray(waPol.device_bound_roles) ? waPol.device_bound_roles.join(", ") : (waPol.device_bound_roles || "") });
  const collectPolicy = () => ({ ...policy, sessions: { ...sessionsPol, client_abs_s: Number(clientAbsS._control.value), max_sessions_per_user: Number(maxSessions._control.value) },
    password: { ...pwPol, history_count: Number(historyCount._control.value), check_common: !!checkCommon._control.checked, max_age_days: Number(maxAgeDays._control.value), ip_rate_max: Number(ipRateMax._control.value), ip_rate_window_s: Number(ipRateWin._control.value) },
    devices: { ...devPol, legacy_role: legacyRole._control.value },
    webauthn: {
      ...waPol,
      rp_id: waRpId._control.value.trim(),
      rp_name: waRpName._control.value.trim() || "Spoolwarden",
      allowed_origins: waOrigins._control.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
      user_verification: waUv._control.value,
      attachment: waAttachment._control.value,
      allow_synced: !!waAllowSynced._control.checked,
      allow_passwordless: !!waAllowPasswordless._control.checked,
      device_bound_roles: waDeviceBoundRoles._control.value.split(",").map((s) => s.trim()).filter(Boolean),
    } });
  // the policy version this form shows (X0009): sent with each save so a save made elsewhere in between is refused, not
  // overwritten; a Hub that sends none is saved as before
  const versionOf = (d) => (d && Number.isInteger(d.policy_version) ? d.policy_version : null);
  let policyVersion = versionOf(data);
  const versioned = (body) => (policyVersion === null ? body : { ...body, policy_version: policyVersion });
  // after this form's own save (reply `r`): the form shows what that save stored, so it keeps the version the reply names.
  // The overview is read again; when it names another version, someone saved in between: the form is rebuilt from that
  // read and the card says so (true), so a newer version is never sent with this form's older values. A failed read
  // keeps the stored version (a later save is then refused if the policy moved on)
  const saved = async (r, targetBox) => {
    if (policyVersion === null) return false;
    const mine = versionOf(r);
    const fresh = await api("enterprise/overview").catch((e) => { if (e && e.locked) throw e; return null; });
    const now = versionOf(fresh);
    if (now !== null && now !== mine) {
      if (out.isConnected) entOverviewPanel(fresh, out);
      if (mine === null) return false;     // the reply named no version: the form simply shows the policy as read
      say(targetBox, SW.t("ent_policy_changed_after_save"), false);
      return true;
    }
    policyVersion = mine ?? policyVersion;
    return false;
  };
  // another save came first: the form is read again and shows the policy as it is now, and the card says why
  const reloadChanged = async (targetBox) => {
    const fresh = await api("enterprise/overview");
    if (!out.isConnected) return;
    entOverviewPanel(fresh, out);
    say(targetBox, SW.t("ent_policy_changed"), false);
  };
  const changedElsewhere = (e) => e && e.status === 409 && e.data && e.data.code === "policy_changed";
  const saveEnterprisePolicy = (targetBox, okKey) => needCode(async () => {
    working(targetBox, SW.t("common_saving"));
    const body = { toggles: collectToggles(), policy: collectPolicy(), code: theCode() };
    try {
      const r = await api("enterprise/toggles", versioned(body));
      loadTrust();                    // sign-in decides the trusted-computers switch, which the Devices card shows
      if (!(await saved(r, targetBox))) say(targetBox, SW.t(okKey), true);
    } catch (e) {
      if (e && e.locked) { SW.result(targetBox, null); throw e; }
      if (changedElsewhere(e)) { await reloadChanged(targetBox); return; }
      if (e && e.status === 409 && e.data && e.data.code === "webauthn_rp_id_in_use") {
        SW.result(targetBox, null);
        const confirmed = await SW.ask({
          kind: "confirm",
          title: SW.t("ent_passkey_retire_title"),
          text: SW.t("ent_passkey_retire_text"),
          confirm: SW.t("ent_passkey_retire_confirm"),
        });
        if (!confirmed) return;
        working(targetBox, SW.t("common_saving"));
        try {
          const r2 = await api("enterprise/toggles", versioned({ ...body, retire_passkeys: true }));
          if (!(await saved(r2, targetBox))) say(targetBox, SW.t(okKey), true);
        } catch (e2) {
          if (e2 && e2.locked) { SW.result(targetBox, null); throw e2; }
          if (changedElsewhere(e2)) { await reloadChanged(targetBox); return; }
          say(targetBox, e2.message, false);
        }
        return;
      }
      say(targetBox, e.message, false);
    }
  });
  const saveBtn = SW.btn(SW.t("common_save"), { cls: "btn--primary", run: () => saveEnterprisePolicy(box, "ent_toggles_saved") });
  const savePolBtn = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => saveEnterprisePolicy(polBox, "ent_policy_saved") });
  const saveWaBtn = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => saveEnterprisePolicy(waBox, "ent_policy_saved") });
  const revokeAllBtn = SW.btn(SW.t("ent_sessions_revoke_all"), { cls: "danger", run: () => asking(polBox, "enterprise/sessions/revoke-all",
    { title: SW.t("ent_sessions_revoke_all_title"), text: SW.t("ent_sessions_revoke_all_text"), confirm: SW.t("ent_sessions_revoke_all") }, () => ({}), () => say(polBox, SW.t("ent_sessions_revoked_all"), true)) });
  out.replaceChildren(
    h("section", { class: "card" }, h("h2", {}, SW.t("ent_overview_title")), h("p", { class: "muted" }, SW.t("ent_overview_desc")), data.counts_locked ? lockNote("lock_hidden_note") : null),
    entDatabaseCard(data.database),
    h("section", { class: "card" }, h("h2", {}, SW.t("ent_toggles_title")), h("div", { class: "ent__toggles" }, ...toggleEls), h("p", {}, h("a", { href: "#settings/security", textContent: SW.t("ent_security_open") })), h("div", { class: "ent__actions" }, saveBtn), box),
    h("section", { class: "card" }, h("h2", {}, SW.t("ent_policy_title")), h("div", { class: "ent__form" }, clientAbsS, maxSessions, historyCount, checkCommon, maxAgeDays, ipRateMax, ipRateWin, legacyRole), h("div", { class: "ent__actions" }, savePolBtn, revokeAllBtn), polBox),
    h("section", { class: "card" }, h("h2", {}, SW.t("ent_passkey_pol_title")), h("div", { class: "ent__form" }, waRpId, waRpName, waOrigins, waUv, waAttachment, waAllowSynced, waAllowPasswordless, waDeviceBoundRoles), h("div", { class: "ent__actions" }, saveWaBtn), waBox),
    h("div", { class: "ent__grid" }, buildMfaSection(mfaBox), buildPwSection(pwBox)),
    buildPasskeysSection(passkeyBox));
}

// The account whose password change is due: the server refuses it every other read, so the page shows this alone.
export const mustChangePassword = () => !!(S && S.enterprise_user && S.enterprise_user.must_change_password);
let passwordCard = null;  // the card of one sign-in, kept: a redraw must not empty what was typed

export function enterprisePasswordCard() {
  const key = S.enterprise_user.session_id;
  if (passwordCard && passwordCard.key === key) return passwordCard.el;
  const next = h("div", { class: "ent__actions" });
  const changed = () => next.replaceChildren(SW.btn(SW.t("auto_continue"), { cls: "btn--primary", run: () => location.reload() }));
  const el = h("div", { class: "ent" }, h("p", { class: "muted" }, SW.t("ent_password_first")),
    buildPwSection(h("div"), changed), next);
  passwordCard = { key, el };
  return el;
}

// The account that has to set up a factor first: the server refuses it every other read, so the page shows this alone.
export const mustEnrol = () => {
  const me = S && S.enterprise_user;
  return !!(me && !me.must_change_password && (me.mfa_enroll_required
    || (me.restrictions || []).some((r) => r === "enrol_factor" || r === "enrol_phr")));
};
let enrolCard = null;     // the card of one sign-in, kept: a redraw must not take away its QR code and recovery codes

export function enterpriseEnrolCard() {
  const me = S.enterprise_user, key = [me.session_id, ...(me.restrictions || [])].join();
  if (enrolCard && enrolCard.key === key) return enrolCard.el;
  const phr = (me.restrictions || []).includes("enrol_phr");     // then only a passkey will do
  const next = h("div", { class: "ent__actions" });
  const enrolled = () => next.replaceChildren(SW.btn(SW.t("auto_continue"), { cls: "btn--primary", run: () => location.reload() }));
  const el = h("div", { class: "ent" }, h("p", { class: "muted" }, SW.t(phr ? "ent_passkey_phr_enroll_required" : "ent_enrol_first")),
    phr ? null : buildMfaSection(h("div"), enrolled), buildPasskeysSection(h("div"), enrolled), next);
  enrolCard = { key, el };
  return el;
}

export function enterpriseTab() {
  entSubTab = entSubTabFromHash();
  const nav = SW.segmented({ legend: SW.t("ent_subtab_legend"), legendSr: true, cls: "ent__nav", name: "ent-subtab", value: entSubTab,
    options: ["overview", "users", "sso", "certs", "activity"].map((value) => ({ value, label: SW.t("ent_tab_" + value) })) });
  const body = h("div", { class: "ent__panel" });
  let lockedOut = false, lastOpen = !!(SW.lock && SW.lock.state !== "locked"), loadGen = 0;
  const runRead = (read, show) => {
    const gen = ++loadGen, startedOpen = !!(SW.lock && SW.lock.state !== "locked");
    return later(readRegion(body, "enterprise", read, (d) => {
      if (!body.isConnected || gen !== loadGen) return;
      if (d && d.counts_locked) lockedOut = true;
      return show(d);
    }, () => !body.isConnected || gen !== loadGen).catch((e) => {
      if (!body.isConnected || gen !== loadGen) return;
      if (e && e.locked) { lockedOut = true; lastOpen = false; if (startedOpen) SW.setLock("locked"); body.replaceChildren(lockNote("lock_hidden_note")); return; }
      throw e;
    }));
  };
  const loadSubTab = () => {
    lockedOut = false;
    if (entSubTab === "overview") return runRead(() => api("enterprise/overview"), (d) => entOverviewPanel(d, body));
    if (entSubTab === "users") return runRead(async () => {
      const u = await api("enterprise/users");
      const [r, sa] = await Promise.all([api("enterprise/roles"), api("enterprise/service-accounts").catch((e) => { if (e && (e.locked || e.status === 503)) throw e; return { accounts: [] }; })]);
      return { users: u.users || [], roles: r.roles || [], builtin_roles: r.builtin_roles || {}, sections: r.sections || {}, service_accounts: sa.accounts || sa.service_accounts || [] };
    }, (d) => entUsersPanel(d, body));
    if (entSubTab === "sso") return runRead(() => api("enterprise/sso"), (d) => entSsoPanel(d, body));
    if (entSubTab === "certs") return runRead(async () => {
      const c = await api("enterprise/certs");
      const net = await api("enterprise/network").catch((e) => { if (e && (e.locked || e.status === 503)) throw e; return {}; });
      return { ...c, network: c.network || net.network || net };
    }, (d) => entCertsPanel(d, body));
    const qs = new URLSearchParams();
    if (entActFilters.category) qs.set("category", entActFilters.category);
    if (entActFilters.user) qs.set("user", entActFilters.user);
    const path = "enterprise/activity" + (qs.toString() ? "?" + qs.toString() : "");
    return runRead(async () => {
      const act = await api(path);
      const siem = await api("enterprise/siem").catch((e) => { if (e && (e.locked || e.status === 503)) throw e; return {}; });
      return { ...act, siem: act.siem || siem.siem || siem, siem_version: siem.policy_version };
    }, (d) => entActivityPanel(d, body, loadSubTab, entActFilters));
  };
  const onLock = () => {
    if (!body.isConnected) { document.removeEventListener("sw:lock", onLock); return; }
    const open = !!(SW.lock && SW.lock.state !== "locked");
    if (open === lastOpen && !(lockedOut && open)) return;
    lastOpen = open;
    if (!open) { lockedOut = true; loadGen++; body._loaded = false; body.replaceChildren(); loadSubTab(); return; }
    lockedOut = false; body._loaded = false; loadSubTab();
  };
  document.addEventListener("sw:lock", onLock);
  nav.addEventListener("change", (e) => {
    if (e.target && e.target.name === "ent-subtab") { entSubTab = e.target.value; history.replaceState(null, "", "#enterprise/" + entSubTab); loadSubTab(); }
  });
  loadSubTab();
  return h("div", { class: "ent" }, nav, body);
}
