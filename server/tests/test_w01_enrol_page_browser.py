"""An account that must set up an authenticator first gets that card on the Hub page, at once and after a reload."""
from __future__ import annotations

import json

import pytest

import enterprise_seal
from spoolwarden import config
from spoolwarden.enterprise import mfa, sessions, users
from test_enterprise_c3_fixes import ADMIN_PW, _multiuser, enterprise_env  # noqa: F401
from test_hub_enterprise_lock import PRELUDE, _WithCookie
from test_hub_page_audit import _serve
from test_hub_presets_ui import AsHttps, _drive

from spoolwarden import helper as setup_helper, setup_page
from starlette.applications import Starlette

pytestmark = pytest.mark.browser_audit

# The page's own steps: sign in, enrol with the code an administrator gave, confirm with the secret the card shows.
SIGN_IN_AND_ENROL = """
const PW = __PW__, ENROL = __ENROL__;
const T = (k) => window.SW_TEXT[k];
const button = (label, root = document) => [...root.querySelectorAll("button")].find((b) => text(b) === label && shown(b));
const user = await until(() => $("input[name=username]"), "the sign-in card");
await sleep(500);
const before = document.body.textContent.toLowerCase();
const type = (el, v) => { el.value = v; el.dispatchEvent(new Event("input", { bubbles: true })); el.dispatchEvent(new Event("change", { bubbles: true })); };
type(user, "boss"); type($("input[name=password]"), PW);
button(T("ent_signin_submit")).click();
const enrol = await until(() => button(T("ent_mfa_enroll_btn")), "the card with the enrol button");
const banner = $("main").textContent.includes(T("ent_enrol_first"));
const disable = !!button(T("ent_mfa_disable_btn"));
enrol.click();
const code = await until(() => $("input[name=enrol_code]"), "the enrol code question");
type(code, ENROL);
button(T("ent_mfa_enroll_btn"), code.closest("dialog") || document).click();
const secret = text(await until(() => $(".ent__qr-wrap .code__text"), "the secret"));
location.hash = "#overview";
await sleep(800);
const kept = text($(".ent__qr-wrap .code__text")) === secret;
const bits = [...secret].map((c) => "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".indexOf(c).toString(2).padStart(5, "0")).join("");
const key = new Uint8Array(bits.match(/.{8}/g).map((b) => parseInt(b, 2)));
const step = new ArrayBuffer(8);
new DataView(step).setUint32(4, Math.floor(Date.now() / 30000));
const mac = new Uint8Array(await crypto.subtle.sign("HMAC",
  await crypto.subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-1" }, false, ["sign"]), step));
const at = mac[19] & 15;
const otp = String((((mac[at] & 127) << 24) | (mac[at + 1] << 16) | (mac[at + 2] << 8) | mac[at + 3]) % 1000000).padStart(6, "0");
type($("input[name=mfa_code]"), otp);
button(T("ent_mfa_confirm_btn"), $("main")).click();
await until(() => button(T("auto_continue"), $("main")), "the button that goes on");
return { before, banner, disable, kept, codes: document.querySelectorAll(".ent__recovery-item").length };
"""

# A page loaded while the account is still held back, at an address other than the Enterprise one.
RELOADED = """
const T = (k) => window.SW_TEXT[k];
location.hash = "#printers";
await until(() => [...document.querySelectorAll("button")].find((b) => text(b) === T("ent_mfa_enroll_btn") && shown(b)), "the card");
await sleep(500);
return { said: document.body.textContent.toLowerCase() };
"""


def _hub(token: str = ""):
    """The Hub page over HTTPS; `token` puts a signed-in browser's cookie on every request."""
    port = [0]     # the port the server got, for the allowed host names

    def _helper(req: dict) -> dict:
        return setup_helper.handle(req)

    _helper.open_file = lambda req: (setup_helper.handle(req), None)
    page = setup_page.SetupPage(helper=_helper, hosts=lambda: {"127.0.0.1", f"127.0.0.1:{port[0]}"})
    app = Starlette(routes=page.routes())
    if token:
        app = _WithCookie(app, sessions.SESSION_COOKIE, token)
    return _serve(AsHttps(app), port)


def _boss():
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=True)
    return boss


def test_the_card_comes_at_sign_in_and_the_enrolment_goes_through(enterprise_env, tmp_path):
    boss = _boss()
    enrol_code, _ = mfa.issue_enrol_code(boss["id"])
    running = _hub()
    try:
        script = SIGN_IN_AND_ENROL.replace("__PW__", json.dumps(ADMIN_PW)).replace("__ENROL__", json.dumps(enrol_code))
        out = _drive(running.url + "/setup", tmp_path, PRELUDE + script)
    finally:
        running.stop()
    assert "login_required" not in out["before"], "the sign-in page says a refusal of its own"
    assert out["banner"] and not out["disable"] and out["kept"] and out["codes"], out
    assert users.get_user(boss["id"])["mfa_enabled"]


def test_the_card_comes_back_after_a_reload(enterprise_env, tmp_path):
    boss = _boss()
    token, _ = enterprise_seal.mint_test_session(users.get_user(boss["id"]), kind="browser", auth_method="local")
    assert "enrol_factor" in sessions.validate_session(token)["restrictions"]
    running = _hub(token)
    try:
        out = _drive(running.url + "/setup", tmp_path, PRELUDE + RELOADED)
    finally:
        running.stop()
    assert "mfa_enroll_required" not in out["said"], "the page says a refusal of its own"


@pytest.mark.parametrize("name,issuer", [("Test Hub", "Spoolwarden%20%28Test%20Hub%29"),
                                         ("a:b", "Spoolwarden%20%28a%20b%29"), ("", "Spoolwarden")])
def test_the_authenticator_entry_carries_the_hubs_name(monkeypatch, name, issuer):
    monkeypatch.setattr(config, "load", lambda: {"server_name": name})
    uri = mfa.provisioning_uri("JBSWY3DPEHPK3PXP", "boss")
    assert uri.startswith(f"otpauth://totp/{issuer}:boss?") and f"&issuer={issuer}&" in uri
