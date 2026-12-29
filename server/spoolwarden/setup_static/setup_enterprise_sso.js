// Enterprise SSO (LDAP, SAML, OIDC, SCIM), Certificates/ACME/Network, and User Activity/SIEM panels.
import { h, api, S, coded, theCode, say, working, pill, boxFor } from "./setup_core.js";
import { change, asking, destroy, entryField, secretSlot, holdSecret } from "./setup_form_kit.js";
import { entFmtTime } from "./setup_enterprise_auth.js";

const SW = globalThis.SW;     // the page's shared widget and text helpers
const ENT_OIDC_DEFAULT_SCOPES = ["openid", "pro" + "file", "email", "groups"].join(" ");     // the scopes asked for when the field is left blank

function entGroupRulesEditor(initialRules) {
  const rules = Array.isArray(initialRules)
    ? initialRules.map((r, i) => ({ group: (r && r.group) || "", role: (r && r.role) || "viewer", priority: r && r.priority != null ? Number(r.priority) : (i + 1) * 10 }))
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
      const upBtn = SW.btn(SW.t("ent_rule_up"), { cls: "btn--ghost", disabled: idx === 0, run: () => { if (idx > 0) { [rules[idx - 1], rules[idx]] = [rules[idx], rules[idx - 1]]; renderRules(); } } });
      const downBtn = SW.btn(SW.t("ent_rule_down"), { cls: "btn--ghost", disabled: idx === rules.length - 1, run: () => { if (idx < rules.length - 1) { [rules[idx + 1], rules[idx]] = [rules[idx], rules[idx + 1]]; renderRules(); } } });
      const rmBtn = SW.btn(SW.t("ent_rule_remove"), { cls: "danger", run: () => { rules.splice(idx, 1); renderRules(); } });
      return h("div", { class: "ent__rule-row" }, grpF, roleF, prioF, h("div", { class: "ent__actions" }, upBtn, downBtn, rmBtn));
    }));
  };
  renderRules();
  const addRuleBtn = SW.btn(SW.t("ent_oidc_rule_add"), { cls: "btn--ghost", icon: "plus", run: () => { rules.push({ group: "", role: "viewer", priority: (rules.length + 1) * 10 }); renderRules(); } });
  return {
    el: h("div", { class: "ent__form" }, h("div", { class: "ent__role-head" }, h("h3", { class: "ent__section-title", textContent: SW.t("ent_oidc_rules_title") }), addRuleBtn), listEl),
    getRules: () => rules.filter((r) => r.group.trim()).map((r) => ({ group: r.group.trim(), role: r.role.trim() || "viewer", priority: Number(r.priority || 0) })),
  };
}

function buildLdapCard(ldap) {
  const ldapBox = boxFor("ent:ldap");
  const url = SW.field({ label: SW.t("ent_ldap_host"), name: "url", mono: true, value: ldap.url || "" });
  const starttls = SW.toggle({ label: SW.t("ent_ldap_tls"), checked: !!ldap.starttls });
  const bindDn = SW.field({ label: SW.t("ent_ldap_bind_dn"), name: "bind_dn", mono: true, optional: true, value: ldap.bind_dn || "" });
  const bindPw = SW.field({ label: SW.t("ent_ldap_bind_pw"), name: "bind_password", type: "secret", optional: true });
  const baseDn = SW.field({ label: SW.t("ent_ldap_base_dn"), name: "base_dn", mono: true, value: ldap.base_dn || "" });
  const filter = SW.field({ label: SW.t("ent_ldap_filter"), name: "user_filter", mono: true, optional: true, value: ldap.user_filter || "(uid={username})" });
  const attrGroup = SW.field({ label: SW.t("ent_ldap_attr_group"), name: "group_attr", mono: true, optional: true, value: ldap.group_attr || "memberOf" });
  const defaultRole = SW.field({ label: SW.t("ent_ldap_default_role"), name: "default_role", optional: true, value: ldap.default_role || "viewer" });
  const ldapPayload = () => {
    const body = { url: url._control.value.trim(), starttls: !!starttls._control.checked, bind_dn: bindDn._control.value.trim(), base_dn: baseDn._control.value.trim(),
      user_filter: filter._control.value.trim(), group_attr: attrGroup._control.value.trim(), default_role: defaultRole._control.value.trim(), verify_tls: ldap.verify_tls !== false };
    if (bindPw._control.value) body.bind_password = bindPw._control.value;
    return body;
  };
  const ldapSave = SW.btn(SW.t("ent_ldap_save"), { cls: "btn--primary", run: () => change(ldapBox, "enterprise/ldap", ldapPayload(), () => say(ldapBox, SW.t("ent_ldap_saved"), true), [bindPw._control]) });
  const ldapClaim = SW.btn(SW.t("ent_ldap_claim"), { cls: "btn--ghost", run: () => {
    const oldHost = entryField({ label: SW.t("ent_ldap_claim_host"), name: "from_host", mono: true }, "ent_ldap_claim_error");
    asking(ldapBox, "enterprise/ldap/claim", { title: SW.t("ent_ldap_claim"), text: SW.t("ent_ldap_claim_text"), fields: [oldHost], confirm: SW.t("ent_ldap_claim_confirm") },
      () => ({ from_host: oldHost._control.value.trim() }), (r) => say(ldapBox, SW.t("ent_ldap_claimed", { count: String((r && r.claimed || []).length) }), true));
  } });
  const ldapConfirm = SW.btn(SW.t("ent_ldap_sync_confirm"), { cls: "btn--ghost", run: () => asking(ldapBox, "enterprise/ldap/sync",
    destroy("ent_ldap_sync_confirm", "ent_ldap_sync_confirm_text", "ent_ldap_sync_confirm_btn"), () => ({ confirm: true }),
    (r) => say(ldapBox, SW.t("ent_ldap_sync_done", { checked: String(r.checked || 0), removed: String(r.removed || 0) }), true)) });
  const ldapTest = SW.btn(SW.t("ent_ldap_test"), { cls: "btn--ghost", run: () => coded(ldapBox, async () => {
    working(ldapBox, SW.t("common_checking"));
    const r = await api("enterprise/ldap/test", { ...ldapPayload(), code: theCode() });
    say(ldapBox, r.reachable ? SW.t("ent_ldap_test_ok") : SW.t("ent_ldap_test_fail", { reason: r.details || r.error || "" }), !!r.reachable);
  }) });
  return h("section", { class: "card" }, h("h2", {}, SW.t("ent_ldap_title")),
    h("div", { class: "ent__form" }, url, starttls, bindDn, bindPw, baseDn, filter, attrGroup, defaultRole),
    h("div", { class: "ent__actions" }, ldapSave, ldapTest, ldapClaim, ldapConfirm), ldapBox);
}

function buildSamlCard(saml) {
  const samlBox = boxFor("ent:saml");
  const idpEntity = SW.field({ label: SW.t("ent_saml_idp_entity"), name: "idp_entity_id", mono: true, value: saml.idp_entity_id || "" });
  const ssoUrl = SW.field({ label: SW.t("ent_saml_sso_url"), name: "idp_sso_url", mono: true, value: saml.idp_sso_url || "" });
  const certPem = SW.field({ label: SW.t("ent_saml_cert"), name: "idp_cert_pem", type: "textarea", mono: true, optional: true, hint: saml.idp_cert_set ? SW.t("ent_saml_cert_kept") : undefined });
  const metaXml = SW.field({ label: SW.t("ent_saml_metadata_xml"), name: "metadata_xml", type: "textarea", mono: true, optional: true });
  const samlSave = SW.btn(SW.t("ent_saml_save"), { cls: "btn--primary", run: () => {
    const pem = certPem._control.value.trim();
    const body = { idp_entity_id: idpEntity._control.value.trim(), idp_sso_url: ssoUrl._control.value.trim() };
    if (pem) { body.idp_cert_pem = pem; body.idp_cert = pem; }     // a blank box sends no certificate: the stored one stays (an empty one would clear it)
    change(samlBox, "enterprise/saml", body, () => say(samlBox, SW.t("ent_saml_saved"), true));
  } });
  const samlImport = SW.btn(SW.t("ent_saml_import"), { cls: "btn--ghost", run: () => change(samlBox, "enterprise/saml/idp-metadata", { metadata_xml: metaXml._control.value }, () => { metaXml._control.value = ""; say(samlBox, SW.t("ent_saml_imported"), true); }) });
  const certRemove = saml.idp_cert_set ? SW.btn(SW.t("ent_saml_cert_remove"), { cls: "danger", run: () => asking(samlBox, "enterprise/saml",
    { title: SW.t("ent_saml_cert_remove_title"), text: SW.t("ent_saml_cert_remove_text"), confirm: SW.t("ent_saml_cert_remove") },
    () => ({ idp_cert_pem: "" }), () => { certPem._control.value = ""; say(samlBox, SW.t("ent_saml_cert_removed"), true); }) }) : null;
  const spKeyBtn = SW.btn(SW.t("ent_saml_sp_key_btn"), { cls: "btn--ghost", run: () => asking(samlBox, "enterprise/saml/sp-key",
    { title: SW.t("ent_saml_sp_key_btn"), text: SW.t("ent_saml_sp_key_text"), confirm: SW.t("ent_saml_sp_key_btn") }, () => ({}),
    () => say(samlBox, SW.t("ent_saml_sp_key_done"), true)) });
  const spDownload = h("a", { class: "btn btn--ghost", href: "/auth/saml/metadata.xml", download: "sp-metadata.xml", textContent: SW.t("ent_saml_sp_download") });
  return h("section", { class: "card" }, h("h2", {}, SW.t("ent_saml_title")), h("div", { class: "ent__form" }, idpEntity, ssoUrl, certPem, metaXml),
    h("div", { class: "ent__actions" }, samlSave, samlImport, spKeyBtn, spDownload, certRemove), samlBox);
}

export function entSsoPanel(data, out) {
  const oidcBox = boxFor("ent:oidc"), scimBox = boxFor("ent:scim"), oidc = data.oidc || {}, scim = data.scim || {};
  const oidcIssuer = SW.field({ label: SW.t("ent_oidc_issuer_url"), name: "oidc_issuer_url", mono: true, value: oidc.issuer_url || "" });
  const oidcClientId = SW.field({ label: SW.t("ent_oidc_client_id"), name: "oidc_client_id", mono: true, value: oidc.client_id || "" });
  const oidcSecret = SW.field({ label: SW.t("ent_oidc_client_secret"), name: "oidc_client_secret", type: "secret", optional: true });
  const oidcScopes = SW.field({ label: SW.t("ent_oidc_scopes"), name: "oidc_scopes", mono: true, optional: true, value: oidc.scopes || ENT_OIDC_DEFAULT_SCOPES });
  const oidcClaim = SW.field({ label: SW.t("ent_oidc_groups_claim"), name: "oidc_groups_claim", mono: true, optional: true, value: oidc.groups_claim || "groups" });
  const rulesEditor = entGroupRulesEditor(oidc.group_rules || []);
  const oidcSave = SW.btn(SW.t("ent_oidc_save"), { cls: "btn--primary", run: () => {
    const body = { issuer_url: oidcIssuer._control.value.trim(), client_id: oidcClientId._control.value.trim(),
      scopes: oidcScopes._control.value.trim() || ENT_OIDC_DEFAULT_SCOPES, groups_claim: oidcClaim._control.value.trim() || "groups", group_rules: rulesEditor.getRules() };
    if (oidcSecret._control.value) body.client_secret = oidcSecret._control.value;
    change(oidcBox, "enterprise/oidc", body, () => say(oidcBox, SW.t("ent_oidc_saved"), true), [oidcSecret._control]);
  } });
  const scimToggle = SW.toggle({ label: SW.t("ent_toggle_scim_enabled"), hint: SW.t("ent_toggle_scim_enabled_hint"), checked: !!(scim.enabled ?? (data.toggles && data.toggles.scim_enabled)) });
  const scimTokenOut = secretSlot("scim");
  const scimSave = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => change(scimBox, "enterprise/scim", { enabled: !!scimToggle._control.checked }, () => say(scimBox, SW.t("ent_scim_saved"), true)) });
  const scimGenBtn = SW.btn(SW.t("ent_scim_gen_token"), { cls: "btn--ghost", run: () => asking(scimBox, "enterprise/scim/token",
    { title: SW.t("ent_scim_gen_token"), text: SW.t("ent_scim_gen_token_text"), confirm: SW.t("ent_scim_gen_token") }, () => ({}),
    (r) => { if (r && r.token) holdSecret("scim", r.token, SW.t("ent_scim_token_once")); say(scimBox, SW.t("ent_scim_token_created"), true); }) });
  out.replaceChildren(
    h("div", { class: "ent__grid" }, buildLdapCard(data.ldap || {}), buildSamlCard(data.saml || {})),
    h("section", { class: "card" }, h("h2", {}, SW.t("ent_oidc_title")), h("div", { class: "ent__form" }, oidcIssuer, oidcClientId, oidcSecret, oidcScopes, oidcClaim, rulesEditor.el), h("div", { class: "ent__actions" }, oidcSave), oidcBox),
    h("section", { class: "card" }, h("h2", {}, SW.t("ent_scim_title")), h("div", { class: "ent__form" }, scimToggle), h("div", { class: "ent__actions" }, scimSave, scimGenBtn), scimTokenOut, scimBox));
}

export function entCertsPanel(data, out) {
  const certBox = boxFor("ent:certs"), caBox = boxFor("ent:ca"), acmeBox = boxFor("ent:acme"), netBox = boxFor("ent:network");
  const c = data.cert || {}, acme = data.acme || {}, net = data.network || {}, csrOut = secretSlot("csr");
  const kvRow = (key, val) => h("div", { class: "kv__row" }, h("dt", { class: "kv__key", textContent: SW.t(key) }), h("dd", { class: "kv__value mono", textContent: val || "—" }));
  const renewBtn = SW.btn(SW.t("ent_cert_renew"), { cls: "btn--primary", run: () => asking(certBox, "enterprise/certs/renew",
    { title: SW.t("ent_cert_renew_title"), text: SW.t("ent_cert_renew_text"), confirm: SW.t("ent_cert_renew") }, () => ({}), () => say(certBox, SW.t("ent_cert_renewed"), true)) });
  const csrBtn = SW.btn(SW.t("ent_cert_csr_btn"), { cls: "btn--ghost", run: () => {
    const cn = SW.field({ label: SW.t("ent_cert_csr_cn"), name: "cn", mono: true, value: (S && S.server_name) || "" });
    const org = SW.field({ label: SW.t("ent_cert_csr_org"), name: "org", optional: true }), sans = SW.field({ label: SW.t("ent_cert_csr_sans"), name: "sans", mono: true, optional: true });
    asking(certBox, "enterprise/certs/csr", { title: SW.t("ent_cert_csr_btn"), fields: [cn, org, sans], confirm: SW.t("ent_cert_csr_btn") },
      () => ({ cn: cn._control.value.trim(), org: org._control.value.trim(), sans: sans._control.value.split(",").map((s) => s.trim()).filter(Boolean) }),
      (r) => { if (r && r.csr) holdSecret("csr", r.csr, "", SW.t("ent_cert_csr_out")); });
  } });
  const upCert = SW.field({ label: SW.t("ent_cert_upload_pem"), name: "cert", type: "textarea", mono: true }), upKey = SW.field({ label: SW.t("ent_cert_upload_key"), name: "key", type: "textarea", mono: true, optional: true });
  const upBtn = SW.btn(SW.t("ent_cert_upload_btn"), { cls: "btn--primary", run: () => change(certBox, "enterprise/certs/upload", { cert: upCert._control.value, key: upKey._control.value, chain: "" }, () => say(certBox, SW.t("ent_cert_uploaded"), true), [upCert._control, upKey._control]) });
  const caStatus = data.ca_installed ? pill(true, SW.t("ent_user_active"), SW.t("ent_user_disabled")) : null;
  const caPem = SW.field({ label: SW.t("ent_cert_ca_pem"), name: "ca_pem", type: "textarea", mono: true, value: "" });
  const caBtn = SW.btn(SW.t("ent_cert_ca_save"), { cls: "btn--primary", run: () => change(caBox, "enterprise/certs/ca", { ca_pem: caPem._control.value }, (r) => say(caBox, r && r.ldap_bind_password_cleared ? SW.t("ent_cert_ca_saved_ldap_pw_cleared") : SW.t("ent_cert_ca_saved"), true)) });
  const acmeDir = SW.field({ label: SW.t("ent_acme_dir_url"), name: "acme_dir_url", mono: true, value: acme.directory_url || "https://acme-v02.api.letsencrypt.org/directory" });
  const acmeEmail = SW.field({ label: SW.t("ent_acme_email"), name: "acme_email", mono: true, optional: true, value: acme.email || "" });
  const acmeDomains = SW.field({ label: SW.t("ent_acme_domains"), name: "acme_domains", mono: true, optional: true, value: Array.isArray(acme.domains) ? acme.domains.join(", ") : (acme.domains || "") });
  const acmeSave = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => change(acmeBox, "enterprise/acme", { directory_url: acmeDir._control.value.trim(), email: acmeEmail._control.value.trim(), domains: acmeDomains._control.value.split(",").map((s) => s.trim()).filter(Boolean) }, () => say(acmeBox, SW.t("ent_acme_saved"), true)) });
  const acmeRenew = SW.btn(SW.t("ent_acme_renew_now"), { cls: "btn--ghost", run: () => asking(acmeBox, "enterprise/acme/renew", { title: SW.t("ent_acme_renew_now"), text: SW.t("ent_acme_renew_text"), confirm: SW.t("ent_acme_renew_now") }, () => ({}), () => say(acmeBox, SW.t("ent_acme_renewed"), true)) });
  const trustedProxies = SW.field({ label: SW.t("ent_net_trusted_proxies"), name: "trusted_proxies", mono: true, optional: true, value: Array.isArray(net.trusted_proxies) ? net.trusted_proxies.join(", ") : (net.trusted_proxies || "") });
  const adminAllowlist = SW.field({ label: SW.t("ent_net_admin_allowlist"), name: "admin_allowlist", mono: true, optional: true, value: Array.isArray(net.admin_allowlist) ? net.admin_allowlist.join(", ") : (net.admin_allowlist || "") });
  const netSave = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => change(netBox, "enterprise/network", { trusted_proxies: trustedProxies._control.value.split(",").map((s) => s.trim()).filter(Boolean), admin_allowlist: adminAllowlist._control.value.split(",").map((s) => s.trim()).filter(Boolean) }, () => say(netBox, SW.t("ent_net_saved"), true)) });
  out.replaceChildren(
    h("section", { class: "card" }, h("h2", {}, SW.t("ent_certs_title")), h("dl", { class: "kv" }, kvRow("ent_cert_subject", c.subject), kvRow("ent_cert_issuer", c.issuer), kvRow("ent_cert_valid_from", entFmtTime(c.not_before || c.valid_from)), kvRow("ent_cert_valid_to", entFmtTime(c.not_after || c.valid_to)), kvRow("ent_cert_fingerprint", c.sha256_fingerprint || c.fingerprint), kvRow("ent_cert_sans", Array.isArray(c.sans) ? c.sans.join(", ") : c.sans)), h("div", { class: "ent__actions" }, renewBtn, csrBtn), csrOut, certBox),
    h("div", { class: "ent__grid" }, h("section", { class: "card" }, h("h2", {}, SW.t("ent_cert_upload_title")), h("div", { class: "ent__form" }, upCert, upKey), h("div", { class: "ent__actions" }, upBtn)),
      h("section", { class: "card" }, h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_cert_ca_title")), caStatus), h("div", { class: "ent__form" }, caPem), h("div", { class: "ent__actions" }, caBtn), caBox)),
    h("div", { class: "ent__grid" }, h("section", { class: "card" }, h("h2", {}, SW.t("ent_acme_title")),
      h("p", { class: "muted" }, SW.t("ent_acme_http01_hint")),
      h("div", { class: "ent__form" }, acmeDir, acmeEmail, acmeDomains), h("div", { class: "ent__actions" }, acmeSave, acmeRenew), acmeBox),
      h("section", { class: "card" }, h("h2", {}, SW.t("ent_net_title")), h("div", { class: "ent__form" }, trustedProxies, adminAllowlist), h("div", { class: "ent__actions" }, netSave), netBox)));
}

export function entActivityPanel(data, out, reload, entActFilters) {
  const box = boxFor("ent:activity"), entries = Array.isArray(data.events) ? data.events : [];
  // an actor is {type, id, name} (or a plain name): never the object itself, which a filter option would print as [object Object]
  const nameOf = (a) => (a && typeof a === "object" ? a.username || a.id || a.name || "" : a || "");
  const actorName = (row) => nameOf(row.actor) || row.user || "";
  const users = Array.isArray(data.users) ? [...new Set(data.users.map(nameOf).filter(Boolean))] : [...new Set(entries.map(actorName).filter(Boolean))];
  const categories = Array.isArray(data.categories) ? data.categories : [...new Set(entries.map((r) => (r.kind || r.action || "").split(".")[0]).filter(Boolean))];
  const userSel = SW.field({ label: SW.t("ent_act_filter_user"), name: "filter_user", type: "select", value: entActFilters.user, options: [{ value: "", label: SW.t("ent_act_filter_all") }, ...users.map((u) => ({ value: u, label: u }))] });
  const catSel = SW.field({ label: SW.t("ent_act_filter_action"), name: "filter_category", type: "select", value: entActFilters.category, options: [{ value: "", label: SW.t("ent_act_filter_all") }, ...categories.map((c) => ({ value: c, label: c }))] });
  userSel._control.addEventListener("change", () => { entActFilters.user = userSel._control.value; reload(); });
  catSel._control.addEventListener("change", () => { entActFilters.category = catSel._control.value; reload(); });
  const qs = new URLSearchParams();
  if (entActFilters.category) qs.set("category", entActFilters.category);
  if (entActFilters.user) qs.set("user", entActFilters.user);
  const csvBtn = h("a", { class: "btn btn--ghost", href: "/setup/api/export/enterprise_activity.csv" + (qs.toString() ? "?" + qs.toString() : ""), download: "enterprise-activity.csv", textContent: SW.t("ent_act_csv") });
  const table = entries.length ? h("div", { class: "ent__table-wrap" }, h("table", { class: "table" },
    h("thead", {}, h("tr", {}, h("th", {}, SW.t("ent_act_col_when")), h("th", {}, SW.t("ent_act_col_user")), h("th", {}, SW.t("ent_act_col_action")), h("th", {}, SW.t("ent_act_col_detail")), h("th", {}, SW.t("ent_act_col_ip")))),
    h("tbody", {}, entries.map((row) => h("tr", {}, h("td", { class: "mono", textContent: entFmtTime(row.at || row.ts || row.when) }), h("td", { class: "mono", textContent: actorName(row) || "—" }),
      h("td", { textContent: row.kind || row.action || "—" }), h("td", { textContent: row.title || row.text || row.summary || row.detail || "—" }), h("td", { class: "mono", textContent: row.ip || (row.data && row.data.ip) || "—" }))))))
    : SW.empty({ icon: "logs", title: SW.t("ent_act_empty_title"), text: SW.t("ent_act_empty_text") });
  const siemBox = boxFor("ent:siem"), siem = data.siem || {};
  const syslogHost = SW.field({ label: SW.t("ent_siem_syslog_host"), name: "syslog_host", mono: true, optional: true, value: siem.syslog_host || "" });
  const syslogPort = SW.field({ label: SW.t("ent_siem_syslog_port"), name: "syslog_port", type: "number", mono: true, value: String(siem.syslog_port ?? 6514) });
  const syslogTls = SW.toggle({ label: SW.t("ent_siem_syslog_tls"), checked: siem.syslog_tls !== false });
  const webhookUrl = SW.field({ label: SW.t("ent_siem_webhook_url"), name: "webhook_url", mono: true, optional: true, value: siem.webhook_url || "" });
  const webhookSecret = SW.field({ label: SW.t("ent_siem_webhook_secret"), name: "webhook_secret", type: "secret", optional: true });
  const siemFormat = SW.field({ label: SW.t("ent_siem_format"), name: "siem_format", type: "select", value: siem.format === "cef" ? "cef" : "json",
    options: [{ value: "json", label: SW.t("ent_siem_format_json") }, { value: "cef", label: SW.t("ent_siem_format_cef") }] });
  const retentionDays = SW.field({ label: SW.t("ent_siem_retention_days"), name: "retention_days", type: "number", mono: true, value: String(siem.retention_days ?? 0) });
  const siemPayload = () => {
    const body = { syslog_host: syslogHost._control.value.trim(), syslog_port: Number(syslogPort._control.value || 6514), syslog_tls: !!syslogTls._control.checked,
      webhook_url: webhookUrl._control.value.trim(), format: siemFormat._control.value, retention_days: Number(retentionDays._control.value || 0) };
    if (webhookSecret._control.value) body.webhook_secret = webhookSecret._control.value;
    return body;
  };
  // a save sends only what was changed in this form, with the policy version it was opened with (X0009): a field nobody
  // touched is never saved over another administrator's change, and a save from before theirs is refused
  const opened = siemPayload();
  const siemChanges = () => {
    const body = Object.fromEntries(Object.entries(siemPayload()).filter(([k, v]) => v !== opened[k]));
    return Number.isInteger(data.siem_version) ? { ...body, policy_version: data.siem_version } : body;
  };
  const siemRefused = async (e) => {
    if (!(e.status === 409 && e.data && e.data.code === "policy_changed")) return false;
    await reload();
    say(siemBox, SW.t("ent_policy_changed"), false);
    return true;
  };
  const siemSave = SW.btn(SW.t("common_save_changes"), { cls: "btn--primary", run: () => change(siemBox, "enterprise/siem", siemChanges(), () => { say(siemBox, SW.t("ent_siem_saved"), true); reload(); }, [webhookSecret._control], siemRefused) });
  const siemTest = SW.btn(SW.t("ent_siem_test_btn"), { cls: "btn--ghost", run: () => coded(siemBox, async () => {
    working(siemBox, SW.t("common_checking"));
    const r = await api("enterprise/siem/test", { ...siemPayload(), code: theCode() });
    say(siemBox, r.ok || r.delivered ? SW.t("ent_siem_test_ok") : SW.t("ent_siem_test_fail", { reason: r.error || r.details || "" }), !!(r.ok || r.delivered));
  }) });
  out.replaceChildren(
    h("section", { class: "card" }, h("div", { class: "ent__role-head" }, h("h2", {}, SW.t("ent_act_title")), csvBtn), h("div", { class: "ent__filters" }, userSel, catSel), table, box),
    h("section", { class: "card" }, h("h2", {}, SW.t("ent_siem_title")), h("div", { class: "ent__form" }, syslogHost, syslogPort, syslogTls, webhookUrl, webhookSecret, siemFormat, retentionDays), h("p", { class: "muted" }, SW.t("ent_siem_retention_hint")), h("div", { class: "ent__actions" }, siemSave, siemTest), siemBox));
}
