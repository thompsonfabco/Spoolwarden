"""An account that must set up an authenticator first gets that card on the Hub page, at once and after a reload."""
from __future__ import annotations

import json

import pytest

import enterprise_seal
from spoolwarden import config, qr
from spoolwarden.enterprise import mfa, sessions, users
from test_enterprise_c3_fixes import ADMIN_PW, _multiuser, enterprise_env  # noqa: F401
from test_hub_enterprise_lock import PRELUDE, _WithCookie
from test_hub_page_audit import _serve
from test_hub_presets_ui import AsHttps, _drive

from spoolwarden import helper as setup_helper, setup_page
from starlette.applications import Starlette

pytestmark = pytest.mark.browser_audit

# What a picture shows, module by module ("1" is dark); it throws when the browser cannot draw the file.
READ_PICTURE = """
const picture = async (img) => {
  await img.decode();
  if (!img.naturalWidth) throw new Error("the picture is not drawn");
  const side = img.naturalWidth, canvas = document.createElement("canvas");
  canvas.width = canvas.height = side;
  const ctx = canvas.getContext("2d");
  ctx.drawImage(img, 0, 0);
  const n = side / 4 - 8;     // four pixels a module, four modules of white on every side
  return Array.from({ length: n }, (_, y) => Array.from({ length: n }, (_, x) =>
    ctx.getImageData((x + 4) * 4 + 2, (y + 4) * 4 + 2, 1, 1).data[0] < 128 ? "1" : "0").join(""));
};
"""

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
const shows = await picture($(".ent__qr-img"));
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
return { before, banner, disable, kept, secret, shows, codes: document.querySelectorAll(".ent__recovery-item").length };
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


def _modules(address: str) -> list[str]:
    return ["".join("1" if dark else "0" for dark in row) for row in qr.modules(address)]


# Every picture the Hub makes of an address: the authenticator entry, and the Devices page's web app and pairing links.
@pytest.mark.parametrize("make,address", [
    (mfa.qr_svg, "otpauth://totp/Spoolwarden%20%28Test%20Hub%29:boss?secret=JBSWY3DPEHPK3PXP&issuer=x"),
    (setup_page.qr_svg, "https://192.168.50.2:7913/app"),
], ids=["authenticator", "devices-page"])
def test_the_picture_is_drawn_and_shows_the_address(enterprise_env, tmp_path, make, address):
    script = READ_PICTURE + """
    const img = new Image();
    img.src = URL.createObjectURL(new Blob([__SVG__], { type: "image/svg+xml" }));      // as the page loads it
    return { shows: await picture(img) };
    """.replace("__SVG__", json.dumps(make(address)))
    running = _hub()
    try:
        out = _drive(running.url + "/setup", tmp_path, script)
    finally:
        running.stop()
    assert out["shows"] == _modules(address)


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
        out = _drive(running.url + "/setup", tmp_path, PRELUDE + READ_PICTURE + script)
    finally:
        running.stop()
    assert "login_required" not in out["before"], "the sign-in page says a refusal of its own"
    assert out["banner"] and not out["disable"] and out["kept"] and out["codes"], out
    assert out["shows"] == _modules(mfa.provisioning_uri(out["secret"], "boss")), "the picture is of another address"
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
