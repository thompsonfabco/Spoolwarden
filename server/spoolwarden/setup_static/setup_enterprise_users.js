// Enterprise Users, Roles, and Service Accounts panel.
import { h, api, theCode, say, boxFor } from "./setup_core.js";
import { change, asking, destroy, entryField, secretSlot, holdSecret } from "./setup_form_kit.js";
import { entFmtTime, entAuthErrorText, passkeyBadgeEl } from "./setup_enterprise_auth.js";

const SW = globalThis.SW;
const ENT_PERM_LEVELS = ["NA", "RO", "RW"];

const entNormLevel = (v) => (v === 0 || v === "0" || v === "NA" ? "NA" : v === 1 || v === "1" || v === "RO" ? "RO" : v === 2 || v === "2" || v === "RW" ? "RW" : null);

const ENT_DEFAULT_SECTIONS = [   // rows shown when the reply names no sections; matches rbac.SECTIONS without production
  { id: "spools", labelKey: "nav_spools", functions: ["spools.inventory", "spools.storage", "spools.import_export", "spools.labels"] },
  { id: "printers", labelKey: "nav_printers", functions: ["printers.manage", "printers.slots", "printers.control", "printers.camera"] },
  { id: "pre" + "sets", labelKey: "nav_slicer_presets", functions: ["pre" + "sets.manage", "pre" + "sets.sync"] },
  { id: "analytics", labelKey: "nav_analytics", functions: ["analytics.view", "analytics.undo"] },
  { id: "recent", labelKey: "nav_recently_added", functions: ["recent.intake", "recent.corrections"] },
  { id: "devices", labelKey: "nav_devices", functions: ["devices.paired", "devices.stations", "devices.readers", "devices.flash", "devices.alerts"] },
  { id: "system", labelKey: "nav_system", functions: ["system.features", "system.settings", "system.backups", "system.updates", "system.logs"] },
  { id: "enterprise", labelKey: "nav_enterprise", functions: ["enterprise.toggles", "enterprise.users", "enterprise.roles", "enterprise.sso", "enterprise.certs", "enterprise.audit"] },
];

function entUserDialog(roles, existing, box) {
  const isEdit = !!existing;
  const roleOpts = (roles || []).map((r) => ({ value: r.id || r.name, label: r.name || r.id }));
  if (!roleOpts.length) roleOpts.push({ value: "administrator", label: "administrator" }, { value: "operator", label: "operator" }, { value: "viewer", label: "viewer" });
  const username = SW.field({ label: SW.t("ent_user_field_username"), name: "username", mono: true, value: existing ? existing.username : "", disabled: isEdit, check: (v) => (v.trim() ? null : SW.t("ent_user_error_username")) });
  const display = SW.field({ label: SW.t("ent_user_field_display"), name: "display_name", optional: true, value: existing ? (existing.display_name || "") : "" });
  const role = SW.field({ label: SW.t("ent_user_field_role"), name: "role", type: "select", value: existing ? (existing.role || roleOpts[0].value) : roleOpts[0].value, options: roleOpts });
  const password = SW.field({ label: SW.t("ent_user_field_password"), name: "password", type: "secret", optional: isEdit, hint: isEdit ? SW.t("ent_user_field_password_hint") : undefined });
  const active = SW.check({ label: SW.t("ent_user_field_active"), name: "active", checked: existing ? existing.active !== false : true });
  const uid = existing ? (existing.id || existing.username) : "", path = isEdit ? `enterprise/users/${encodeURIComponent(uid)}` : "enterprise/users";
  asking(box, path, { title: SW.t(isEdit ? "ent_users_edit" : "ent_users_add"), fields: [username, display, role, password], body: [active], confirm: SW.t("common_save") }, () => {
    const body = { username: username._control.value.trim(), display_name: display._control.value.trim(), role: role._control.value, active: !!active._control.checked, enabled: !!active._control.checked };
    if (!isEdit && password._control.value) body.password = password._control.value;
    return body;
  }, async () => {
    if (isEdit && password._control.value) {
      try { await api(`enterprise/users/${encodeURIComponent(uid)}/password`, { password: password._control.value, code: theCode() }); }
      catch (err) { say(box, err.message, false); return; }
    }
    say(box, SW.t("ent_user_saved"), true);
  });
}

function entPermSegment(name, value, labelText, onChange) {
  const seg = SW.segmented({ legend: labelText, legendSr: true, name, value: ENT_PERM_LEVELS.includes(value) ? value : "NA",
    options: ENT_PERM_LEVELS.map((lvl) => ({ value: lvl, label: SW.t("ent_perm_" + lvl.toLowerCase()) })) });
  seg.addEventListener("change", (e) => { if (e.target && e.target.name === name) onChange(e.target.value); });
  return seg;
}

// A built-in role cannot be changed, so its level is read as text rather than offered as a control.
const entPermText = (value) => h("span", { class: "ent__func-level", textContent: SW.t("ent_perm_" + (ENT_PERM_LEVELS.includes(value) ? value : "NA").toLowerCase()) });

function buildRoleSectionRow(roleId, sec, secLevels, funcLevels, legacyPerms, builtin) {
  const fnKey = (secId, fn) => (fn.includes(".") ? fn : `${secId}.${fn}`);
  const secLabel = sec.labelKey ? SW.t(sec.labelKey) : (sec.label || sec.id);
  const funcs = Array.isArray(sec.functions) && sec.functions.length ? sec.functions : ["view"];
  const secLegacy = legacyPerms[sec.id] && typeof legacyPerms[sec.id] === "object" ? legacyPerms[sec.id] : {};
  const currentVals = funcs.map((fn) => { const k = fnKey(sec.id, fn); return funcLevels[k] || funcLevels[fn] || entNormLevel(secLegacy[fn]) || entNormLevel(secLegacy[k]) || (sec.id === "production" ? "NA" : secLevels[sec.id]) || "NA"; });
  const masterVal = secLevels[sec.id] || (currentVals.every((v) => v === currentVals[0]) ? currentVals[0] : "NA");
  secLevels[sec.id] = ENT_PERM_LEVELS.includes(masterVal) ? masterVal : "NA";
  const funcSegs = {};
  const masterSeg = builtin ? entPermText(secLevels[sec.id]) : entPermSegment(`master-${roleId}-${sec.id}`, secLevels[sec.id], `${secLabel} ${SW.t("ent_perm_master")}`, (lvl) => {
    secLevels[sec.id] = lvl;
    for (const fn of funcs) { funcLevels[fnKey(sec.id, fn)] = lvl; const fSeg = funcSegs[fn]; if (fSeg) for (const inp of fSeg.querySelectorAll("input[type=radio]")) inp.checked = inp.value === lvl; }
  });
  const funcEls = funcs.map((fn, idx) => {
    const k = fnKey(sec.id, fn);
    funcLevels[k] = ENT_PERM_LEVELS.includes(currentVals[idx]) ? currentVals[idx] : "NA";
    const fSeg = builtin ? entPermText(funcLevels[k]) : entPermSegment(`fn-${roleId}-${sec.id}-${fn}`, funcLevels[k], `${secLabel} ${fn}`, (lvl) => {
      funcLevels[k] = lvl; if (funcs.every((f) => funcLevels[fnKey(sec.id, f)] === lvl)) secLevels[sec.id] = lvl;
    });
    funcSegs[fn] = fSeg;
    return h("div", { class: "ent__func-row" }, h("span", { class: "ent__func-name", textContent: fn }), fSeg);
  });
  return h("div", { class: "ent__section" }, h("div", { class: "ent__section-head" }, h("h4", { class: "ent__section-title", textContent: secLabel }), sec.id === "production" ? null : masterSeg), h("div", { class: "ent__funcs" }, ...funcEls));
}

function entRoleCard(role, sections, box) {
  const roleId = role.id || role.name, secLevels = {}, funcLevels = {};
  for (const [k, v] of Object.entries(role.sections || {})) { const norm = entNormLevel(v); if (norm) secLevels[k] = norm; }
  for (const [k, v] of Object.entries(role.functions || role.overrides || {})) { const norm = entNormLevel(v); if (norm) funcLevels[k] = norm; }
  const legacyPerms = role.permissions || {};
  const sectionRows = (sections || ENT_DEFAULT_SECTIONS).map((sec) => buildRoleSectionRow(roleId, sec, secLevels, funcLevels, legacyPerms, !!role.builtin));
  const saveBtn = role.builtin ? null : SW.btn(SW.t("ent_role_save"), { cls: "btn--primary", run: () => change(box, "enterprise/roles", { id: roleId, ...(role.baseline ? { baseline: role.baseline } : {}), name: role.name, sections: secLevels, functions: funcLevels, overrides: funcLevels }, () => say(box, SW.t("ent_role_saved"), true)) });
  const delBtn = role.builtin ? null : SW.btn(SW.t("ent_role_delete"), { cls: "danger", run: () => asking(box, `enterprise/roles/${encodeURIComponent(roleId)}/delete`,
    destroy("ent_role_delete_title", "ent_role_delete_text", "ent_role_delete", { role: role.name }), () => ({}), () => say(box, SW.t("ent_role_deleted"), true)) });
  const hintId = `ent-role-${roleId}-hint`, nameId = `ent-role-${roleId}-name`;   // tie a built-in card's name and hint to the card
  const cardProps = { class: "ent__role-card", ...(role.builtin ? { role: "group", "aria-labelledby": nameId, "aria-describedby": hintId } : {}) };
  return h("div", cardProps, h("div", { class: "ent__role-head" }, h("h3", { class: "ent__role-name", ...(role.builtin ? { id: nameId } : {}), textContent: role.name }), h("div", { class: "ent__actions" }, saveBtn, delBtn)), role.builtin ? h("p", { class: "field__hint", id: hintId, textContent: SW.t("ent_role_builtin_hint") }) : null, ...sectionRows);
}

async function openUserPasskeysDialog(u, userBox) {
  const uid = u.id || u.username;
  const dlgBox = boxFor("ent:user-passkeys");
  SW.result(dlgBox, null);
  let creds = [];
  try {
    const res = await api(`enterprise/users/${encodeURIComponent(uid)}/credentials`);
    creds = Array.isArray(res && res.credentials) ? res.credentials : [];
  } catch (err) {
    if (err && err.locked) throw err;
    say(userBox, entAuthErrorText(err), false);
    return;
  }
  const listWrap = h("div", { class: "ent__form" });
  const renderList = () => {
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
          SW.busy(removeBtn, SW.t("common_working"));
          try {
            await api(`auth/factors/${encodeURIComponent(c.id)}/revoke`, { user_id: uid });
            creds = creds.filter((item) => item.id !== c.id);
            say(dlgBox, SW.t("ent_passkey_revoked"), true);
            renderList();
          } catch (e) {
            say(dlgBox, entAuthErrorText(e), false);
          } finally {
            SW.idle(removeBtn);
          }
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
  };
  renderList();
  await SW.ask({
    kind: "info",
    wide: true,
    title: SW.t("ent_user_passkeys_title", { user: u.username }),
    body: h("div", { class: "ent__form" }, listWrap, dlgBox),
    cancel: SW.t("common_close"),
  });
}

function buildUsersTable(users, roles, userBox) {
  if (!users.length) return SW.empty({ icon: "devices", title: SW.t("ent_users_empty_title"), text: SW.t("ent_users_empty_text") });
  return h("div", { class: "ent__table-wrap" }, h("table", { class: "table" },
    h("thead", {}, h("tr", {}, h("th", {}, SW.t("ent_user_col_name")), h("th", {}, SW.t("ent_user_col_display")), h("th", {}, SW.t("ent_user_col_role")),
      h("th", {}, SW.t("ent_user_col_source")), h("th", {}, SW.t("ent_user_col_status")), h("th", {}, SW.t("ent_user_col_actions")))),
    h("tbody", {}, users.map((u) => h("tr", {},
      h("td", { class: "mono", textContent: u.username }), h("td", { textContent: u.display_name || "—" }),
      h("td", { textContent: u.role || "—" }), h("td", { textContent: u.source || "local" }),
      h("td", {}, SW.status(u.active === false ? "off" : "ok", { small: true, text: SW.t(u.active === false ? "ent_user_disabled" : "ent_user_active") })),
      h("td", {}, h("div", { class: "ent__actions" },
        SW.btn(SW.t("ent_user_edit_btn"), { cls: "btn--ghost", run: () => entUserDialog(roles, u, userBox) }),
        (u.source || "local") === "local"
          ? SW.btn(SW.t("ent_user_mfa_code_btn"), { cls: "btn--ghost", run: () => asking(userBox, `enterprise/users/${encodeURIComponent(u.id || u.username)}/mfa-enrol-code`,
            { title: SW.t("ent_user_mfa_code_title", { user: u.username }), text: SW.t("ent_user_mfa_code_text"), confirm: SW.t("ent_user_mfa_code_btn") },
            () => ({}), (r) => say(userBox, SW.t("ent_user_mfa_code_done", { user: u.username, code: r.enrol_code, minutes: Math.round((r.ttl_s || 0) / 60) }), true)) })
          : h("span", { class: "muted", textContent: SW.t("ent_user_mfa_idp") }),
        (u.source || "local") === "local"
          ? SW.btn(SW.t("ent_user_passkeys_btn"), { cls: "btn--ghost", run: () => openUserPasskeysDialog(u, userBox) })
          : null,
        SW.btn(SW.t("ent_user_reset_mfa_btn"), { cls: "btn--ghost", run: () => asking(userBox, `enterprise/users/${encodeURIComponent(u.id || u.username)}/reset-mfa`,
          destroy("ent_user_reset_mfa_title", "ent_user_reset_mfa_text", "ent_user_reset_mfa_btn", { user: u.username }), () => ({}), () => say(userBox, SW.t("ent_user_reset_mfa_done"), true)) }),
        SW.btn(SW.t("ent_user_delete_btn"), { cls: "danger", run: () => asking(userBox, `enterprise/users/${encodeURIComponent(u.id || u.username)}/delete`,
          destroy("ent_user_delete_title", "ent_user_delete_text", "ent_user_delete_btn", { user: u.username }), () => ({}), () => say(userBox, SW.t("ent_user_removed"), true)) }))))))));
}

const SA_MAX_DAYS = 3650;      // longest service account lifetime the Hub accepts (enterprise/service_accounts.py MAX_LIFETIME_DAYS)

function buildServiceAccountsCard(data, roles) {
  const saBox = boxFor("ent:sa"), saTokenOut = secretSlot("sa"), serviceAccounts = Array.isArray(data.service_accounts) ? data.service_accounts : [];
  const roleOpts = roles.length ? roles.map((r) => ({ value: r.id || r.name, label: r.name || r.id }))
    : [{ value: "operator", label: "operator" }, { value: "viewer", label: "viewer" }, { value: "administrator", label: "administrator" }];
  const addSaBtn = SW.btn(SW.t("ent_sa_add"), { cls: "btn--primary", icon: "plus", run: () => {
    const nameF = SW.field({ label: SW.t("ent_sa_field_name"), name: "sa_name", mono: true, check: (v) => (v.trim() ? null : SW.t("ent_sa_error_name")) });
    const roleF = SW.field({ label: SW.t("ent_sa_field_role"), name: "sa_role", type: "select", value: roleOpts[0].value, options: roleOpts });
    const expF = SW.field({ label: SW.t("ent_sa_field_expires"), name: "sa_expires", type: "number", mono: true, value: "90",
      check: (v) => (v.trim() === "" || (/^\d+$/.test(v.trim()) && Number(v) >= 1 && Number(v) <= SA_MAX_DAYS) ? null : SW.t("ent_sa_error_expires")) });
    const cidrF = SW.field({ label: SW.t("ent_sa_field_cidrs"), name: "sa_cidrs", mono: true, optional: true });
    asking(saBox, "enterprise/service-accounts", { title: SW.t("ent_sa_add"), fields: [nameF, roleF, expF, cidrF], confirm: SW.t("ent_sa_create_btn") },
      () => ({ name: nameF._control.value.trim(), role: roleF._control.value, ...(expF._control.value.trim() ? { expires_days: Number(expF._control.value) } : {}), allowed_cidrs: cidrF._control.value.split(",").map((s) => s.trim()).filter(Boolean) }),
      (r) => { if (r && r.token) holdSecret("sa", r.token, SW.t("ent_sa_token_once")); say(saBox, SW.t("ent_sa_created"), true); });
  } });
  const saBody = serviceAccounts.length ? h("div", { class: "ent__table-wrap" }, h("table", { class: "table" },
    h("thead", {}, h("tr", {}, h("th", {}, SW.t("ent_sa_col_name")), h("th", {}, SW.t("ent_sa_col_prefix")), h("th", {}, SW.t("ent_sa_col_role")),
      h("th", {}, SW.t("ent_sa_col_expires")), h("th", {}, SW.t("ent_sa_col_cidrs")), h("th", {}, SW.t("ent_user_col_actions")))),
    h("tbody", {}, serviceAccounts.map((sa) => {
      const cidrs = Array.isArray(sa.allowed_cidrs) ? sa.allowed_cidrs : (Array.isArray(sa.cidr_allowlist) ? sa.cidr_allowlist : []);
      return h("tr", {}, h("td", { class: "mono", textContent: sa.name || "—" }), h("td", { class: "mono", textContent: sa.id || sa.prefix || "—" }),
        h("td", { textContent: sa.role || "—" }), h("td", { class: "mono", textContent: sa.expires_at ? entFmtTime(sa.expires_at) : "—" }),
        h("td", { class: "mono", textContent: cidrs.length ? cidrs.join(", ") : "—" }),
        h("td", {}, SW.btn(SW.t("ent_sa_revoke_btn"), { cls: "danger", run: () => asking(saBox, `enterprise/service-accounts/${encodeURIComponent(sa.id)}/revoke`,
          destroy("ent_sa_revoke_title", "ent_sa_revoke_text", "ent_sa_revoke_btn", { name: sa.name || sa.id }), () => ({}), () => say(saBox, SW.t("ent_sa_revoked"), true)) })));
    })))) : SW.empty({ icon: "devices", title: SW.t("ent_sa_empty_title"), text: SW.t("ent_sa_empty_text") });
  return h("section", { class: "card" }, h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_sa_title")), addSaBtn), saTokenOut, saBody, saBox);
}

export function entUsersPanel(data, out) {
  const userBox = boxFor("ent:users"), roleBox = boxFor("ent:roles");
  const users = Array.isArray(data.users) ? data.users : [], customRoles = Array.isArray(data.roles) ? data.roles : [];
  const builtinRoles = Object.entries(data.builtin_roles || {}).map(([id, r]) => ({
    id, name: (r && r.name) || id, builtin: true, sections: (r && r.sections) || {}, functions: (r && (r.functions || r.overrides)) || {}, permissions: (r && r.permissions) || {},
  }));
  const seenRoleIds = new Set(customRoles.map((r) => r.id || r.name));
  const roles = [...builtinRoles.filter((r) => !seenRoleIds.has(r.id)), ...customRoles];
  const rawSec = data.sections;
  const supplied = Array.isArray(rawSec) && rawSec.length ? rawSec
    : (rawSec && typeof rawSec === "object" && Object.keys(rawSec).length
      ? Object.entries(rawSec).map(([id, v]) => ({ id, label: (!Array.isArray(v) && v && v.label) || id, functions: Array.isArray(v) ? v : v?.functions }))
      : ENT_DEFAULT_SECTIONS);
  const sections = supplied.filter(sec => sec.id !== "production" || (Array.isArray(sec.functions) && sec.functions.length));
  const addUserBtn = SW.btn(SW.t("ent_users_add"), { cls: "btn--primary", icon: "plus", run: () => entUserDialog(roles, null, userBox) });
  const addRoleBtn = SW.btn(SW.t("ent_roles_add"), { cls: "btn--primary", icon: "plus", run: () => {
    const nameField = entryField({ label: SW.t("ent_role_name"), name: "name", mono: true }, "ent_role_error_name");
    asking(roleBox, "enterprise/roles", { title: SW.t("ent_roles_add"), fields: [nameField], confirm: SW.t("ent_role_save") },
      () => ({ name: nameField._control.value.trim(), sections: {}, functions: {} }), () => say(roleBox, SW.t("ent_role_saved"), true));
  } });
  const rolesBody = roles.length ? h("div", { class: "ent__roles" }, roles.map((r) => entRoleCard(r, sections, roleBox)))
    : SW.empty({ icon: "shield", title: SW.t("ent_roles_empty_title"), text: SW.t("ent_roles_empty_text") });
  out.replaceChildren(
    h("section", { class: "card" }, h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_users_title")), addUserBtn), buildUsersTable(users, roles, userBox), userBox),
    h("section", { class: "card" }, h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_roles_title")), addRoleBtn), rolesBody, roleBox),
    buildServiceAccountsCard(data, roles));
}
