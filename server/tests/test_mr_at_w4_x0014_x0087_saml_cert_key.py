"""MR-AT-W4 X0014 / X0087: the SAML card keeps the stored IdP certificate when its box is left blank, removes it only by an
explicit button, and has a button for the SP signing key (RTA-X0014, RTA-X0087). Real Hub page. Transport controls: the
state answer says Enterprise is on, and the Enterprise routes (whose real answers need PostgreSQL) answer as the real ones
do (routes_sso.py: an absent idp_cert_pem leaves the stored one, "" clears it)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls: Enterprise on; the SSO read says a certificate is stored; the saves and the key route answer ok
ARM = ('window.__patch["GET /setup/api/state"] = (j) => ({ ...j, modules: [...(j.modules || []).filter((m) => m.name !== "enterprise"), { name: "enterprise", on: true }] });\n'
       'window.__patch["POST /setup/api/state"] = window.__patch["GET /setup/api/state"];\n'
       'window.__fake["GET /setup/api/enterprise/sso"] = () => ({ json: { ldap: {}, oidc: {}, scim: {}, saml: { idp_entity_id: "https://idp.example/meta", idp_sso_url: "https://idp.example/sso", idp_cert_set: true, sp_key_set: false } } });\n'
       'window.__fake["POST /setup/api/enterprise/saml"] = () => ({ json: { ok: true } });\n'
       'window.__fake["POST /setup/api/enterprise/saml/sp-key"] = () => ({ json: { ok: true, sp_key_set: true } });\n')

# the page script: opens the SAML card, then runs `STEP` (set per test) and reads back the requests the page made
OPEN = """
location.hash = "#enterprise/sso";
await pageUp();
await unlockWithCode();
const card = await until(() => $$("section.card").find((s) => s.querySelector("h2")?.textContent.trim() === T("ent_saml_title") && s.querySelector("input[name=idp_entity_id]")), "the SAML card");
await sleep(300);
"""

# presses the card's Save button with the certificate box left blank
SAVE_BLANK = OPEN + """
btnIn(card, T("ent_saml_save")).click();
await until(() => calls("enterprise/saml").length, "the save request");
return { bodies: calls("enterprise/saml").filter((c) => c.key === "POST /setup/api/enterprise/saml").map((c) => JSON.parse(c.body)) };
"""

# presses the card's button of the given label and confirms the dialog that follows, if any
PRESS = OPEN + """
const label = "__LABEL__";
const b = btnIn(card, label);
if (!b) return { found: false, buttons: $$("button", card).map((x) => x.textContent.trim()) };
b.click();
const dlg = await maybe(() => $("dialog[open]"), 30);
if (dlg) btnIn(dlg, label).click();
await sleep(1500);
return { found: true, dialog: !!dlg, posts: window.__calls.filter((c) => c.key.startsWith("POST /setup/api/enterprise/saml")).map((c) => ({ key: c.key, body: JSON.parse(c.body) })) };
"""


def test_a_blank_certificate_box_does_not_send_a_certificate(hub, tmp_path):
    out = drive(hub, tmp_path, "w4_x0014_save", SAVE_BLANK, ARM)
    assert out["bodies"], "no save request"
    body = out["bodies"][0]
    assert "idp_cert_pem" not in body and "idp_cert" not in body, f"the save sends an empty certificate, which clears the stored one: {body}"
    assert body["idp_entity_id"] == "https://idp.example/meta"


def test_the_certificate_is_removed_only_by_its_own_button(hub, tmp_path):
    out = drive(hub, tmp_path, "w4_x0014_remove", PRESS.replace("__LABEL__", T("ent_saml_cert_remove")), ARM)
    assert out["found"], f"the card has no remove-certificate button: {out.get('buttons')}"
    assert out["dialog"], "removing the certificate is not confirmed"
    sent = [p["body"] for p in out["posts"] if p["key"] == "POST /setup/api/enterprise/saml"]
    assert sent and sent[0].get("idp_cert_pem") == "", f"the remove button did not send an empty certificate: {sent}"


def test_the_card_has_a_button_for_the_sp_signing_key(hub, tmp_path):
    out = drive(hub, tmp_path, "w4_x0087_key", PRESS.replace("__LABEL__", T("ent_saml_sp_key_btn")), ARM)
    assert out["found"], f"the card has no SP key button: {out.get('buttons')}"
    assert [p for p in out["posts"] if p["key"] == "POST /setup/api/enterprise/saml/sp-key"], "the button did not call the SP key route"
