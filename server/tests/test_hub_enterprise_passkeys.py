"""End-to-end Enterprise Passkeys (WebAuthn) Hub UI flows in headless Chromium."""
from __future__ import annotations

import os
import secrets

import pytest
from starlette.applications import Starlette

import enterprise_seal
from spoolwarden import helper as setup_helper, setup_page
from spoolwarden.enterprise import mfa, policy, sessions, users
from test_enterprise_c3_fixes import (  # noqa: F401
    ADMIN_PW,
    CODE as ENT_CODE,
    _multiuser,
    enterprise_env,
)
from test_hub_enterprise_lock import PRELUDE, _WithCookie
from test_hub_page_audit import _serve
from test_hub_presets_ui import AsHttps, _drive


# WebCrypto P-256 virtual authenticator shim injected into the browser (persisted in localStorage across sign-out).
WEBAUTHN_SHIM_JS = r"""
(() => {
  const b64u = (buf) => {
    const u = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    let s = "";
    for (let i = 0; i < u.length; i++) s += String.fromCharCode(u[i]);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  };
  const fromB64u = (str) => {
    const pad = str + "=".repeat((4 - (str.length % 4)) % 4);
    const bin = atob(pad.replace(/-/g, "+").replace(/_/g, "/"));
    const u = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
    return u;
  };
  const concat = (...arrs) => {
    const total = arrs.reduce((a, b) => a + b.length, 0);
    const out = new Uint8Array(total);
    let off = 0;
    for (const a of arrs) { out.set(a, off); off += a.length; }
    return out;
  };
  const cborBytes = (u) => {
    if (u.length < 24) return concat(new Uint8Array([0x40 + u.length]), u);
    return concat(new Uint8Array([0x58, u.length]), u);
  };
  const cborText = (s) => {
    const u = new TextEncoder().encode(s);
    if (u.length < 24) return concat(new Uint8Array([0x60 + u.length]), u);
    return concat(new Uint8Array([0x78, u.length]), u);
  };
  const cborInt = (n) => {
    if (n >= 0 && n < 24) return new Uint8Array([n]);
    if (n >= 0 && n < 256) return new Uint8Array([0x18, n]);
    if (n < 0 && n >= -24) return new Uint8Array([0x20 + (-1 - n)]);
    return new Uint8Array([0x38, -1 - n]);
  };
  const p1363ToDer = (sigBuf) => {
    const sig = new Uint8Array(sigBuf);
    const trim = (arr) => {
      let i = 0;
      while (i < arr.length - 1 && arr[i] === 0 && (arr[i + 1] & 0x80) === 0) i++;
      const s = arr.slice(i);
      return (s[0] & 0x80) ? concat(new Uint8Array([0]), s) : s;
    };
    const r = trim(sig.slice(0, 32));
    const s = trim(sig.slice(32, 64));
    return concat(
      new Uint8Array([0x30, 4 + r.length + s.length, 0x02, r.length]),
      r,
      new Uint8Array([0x02, s.length]),
      s
    );
  };

  const STORE_KEY = "__fk_webauthn_mock_v1";
  const loadStore = () => {
    try { return JSON.parse(localStorage.getItem(STORE_KEY) || "null"); } catch { return null; }
  };
  const saveStore = (v) => localStorage.setItem(STORE_KEY, JSON.stringify(v));

  const mockCreds = {
    async create({ publicKey }) {
      const kp = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
      const jwkPub = await crypto.subtle.exportKey("jwk", kp.publicKey);
      const jwkPriv = await crypto.subtle.exportKey("jwk", kp.privateKey);
      const x = fromB64u(jwkPub.x);
      const y = fromB64u(jwkPub.y);
      // COSE_Key ES256: {1: 2, 3: -7, -1: 1, -2: x, -3: y}
      const coseKey = concat(
        new Uint8Array([0xa5]),
        cborInt(1), cborInt(2),
        cborInt(3), cborInt(-7),
        cborInt(-1), cborInt(1),
        cborInt(-2), cborBytes(x),
        cborInt(-3), cborBytes(y)
      );
      const credId = crypto.getRandomValues(new Uint8Array(32));
      const rpHash = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(publicKey.rp.id)));
      const aaguid = new Uint8Array(16);
      const idLen = new Uint8Array([0, credId.length]);
      const flags = new Uint8Array([0x45, 0, 0, 0, 0]); // UP|UV|AT, signCount=0
      const authData = concat(rpHash, flags, aaguid, idLen, credId, coseKey);
      const attObj = concat(
        new Uint8Array([0xa3]),
        cborText("fmt"), cborText("none"),
        cborText("attStmt"), new Uint8Array([0xa0]),
        cborText("authData"), cborBytes(authData)
      );
      const clientData = new TextEncoder().encode(JSON.stringify({
        type: "webauthn.create",
        challenge: b64u(publicKey.challenge),
        origin: location.origin,
        crossOrigin: false,
      }));
      const userHandle = new Uint8Array(publicKey.user.id);
      saveStore({ credId: b64u(credId), userHandle: b64u(userHandle), jwkPriv, signCount: 0 });
      return {
        id: b64u(credId),
        rawId: credId.buffer,
        type: "public-key",
        response: {
          clientDataJSON: clientData.buffer,
          attestationObject: attObj.buffer,
          getTransports: () => ["internal"],
        },
      };
    },
    async get({ publicKey }) {
      const rec = loadStore();
      if (!rec) throw new Error("No mock passkey enrolled");
      rec.signCount += 1;
      saveStore(rec);
      const credId = fromB64u(rec.credId);
      const userHandle = fromB64u(rec.userHandle);
      const rpHash = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(publicKey.rpId)));
      const sc = new Uint8Array(4);
      new DataView(sc.buffer).setUint32(0, rec.signCount, false);
      const authData = concat(rpHash, new Uint8Array([0x05]), sc); // UP|UV
      const clientData = new TextEncoder().encode(JSON.stringify({
        type: "webauthn.get",
        challenge: b64u(publicKey.challenge),
        origin: location.origin,
        crossOrigin: false,
      }));
      const cHash = new Uint8Array(await crypto.subtle.digest("SHA-256", clientData));
      const privKey = await crypto.subtle.importKey("jwk", rec.jwkPriv, { name: "ECDSA", namedCurve: "P-256" }, false, ["sign"]);
      const rawSig = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, privKey, concat(authData, cHash));
      const derSig = p1363ToDer(rawSig);
      return {
        id: b64u(credId),
        rawId: credId.buffer,
        type: "public-key",
        response: {
          clientDataJSON: clientData.buffer,
          authenticatorData: authData.buffer,
          signature: derSig.buffer,
          userHandle: userHandle.buffer,
        },
      };
    },
  };
  try {
    Object.defineProperty(navigator, "credentials", { configurable: true, value: mockCreds });
  } catch {
    navigator.credentials.create = mockCreds.create;
    navigator.credentials.get = mockCreds.get;
  }
})();
"""


def _start_passkey_hub():
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    _multiuser(mfa_require_admins=False, mfa_require_all_local=False)
    totp_secret, _ = enterprise_seal.enrol_totp(boss["id"])
    ref = secrets.token_urlsafe(24)
    r1 = setup_helper.handle(
        {
            "op": "enterprise_factor_verify",
            "pending_ref": ref,
            "provider": "password",
            "username": "boss",
            "proof": {"password": ADMIN_PW},
        }
    )
    assert r1.get("ok") is True
    r2 = setup_helper.handle(
        {
            "op": "enterprise_factor_verify",
            "pending_ref": ref,
            "provider": "totp",
            "user_id": boss["id"],
            "proof": {"code": mfa.totp_code(totp_secret)},
        }
    )
    assert r2.get("ok") is True
    r3 = setup_helper.handle(
        {
            "op": "enterprise_session_create_local",
            "pending_ref": ref,
            "kind": "browser",
            "client_type": "hub",
            "client_ip": "127.0.0.1",
            "user_agent": "pytest",
        }
    )
    assert r3.get("ok") is True and r3.get("sealed") is True
    tok = str(r3["token"])
    port = [0]

    def _helper(req: dict) -> dict:
        return setup_helper.handle(req)

    def _open_file(req: dict):
        r = setup_helper.handle(req)
        fd = r.pop("fd", None)
        return r, (os.fdopen(fd, "rb") if fd is not None else None)

    _helper.open_file = _open_file
    page = setup_page.SetupPage(
        helper=_helper,
        hosts=lambda: {"localhost", f"localhost:{port[0]}", "127.0.0.1", f"127.0.0.1:{port[0]}"},
    )
    app = Starlette(routes=page.routes())
    app = _WithCookie(app, sessions.SESSION_COOKIE, tok)
    return _serve(AsHttps(app), port), port


def test_hub_passkeys_configure_register_passwordless_2fa_and_remove(enterprise_env, tmp_path):
    running, port = _start_passkey_hub()
    try:
        origin = f"http://localhost:{port[0]}"
        script = (
            PRELUDE
            + WEBAUTHN_SHIM_JS
            + """
const ORIGIN = "__ORIGIN__";
const ADMIN_PW = "__ADMIN_PW__";

// 1. Navigate to Enterprise -> Overview/Policy and configure WebAuthn (rp_id=localhost, allowed_origins=[ORIGIN])
location.hash = "#enterprise/overview";
const rpInput = await until(() => $('input[name="webauthn_rp_id"]'), "webauthn_rp_id input");
const origInput = await until(() => $('textarea[name="webauthn_allowed_origins"]'), "webauthn_allowed_origins textarea");
rpInput.value = "localhost";
rpInput.dispatchEvent(new Event("input", { bubbles: true }));
origInput.value = ORIGIN;
origInput.dispatchEvent(new Event("input", { bubbles: true }));

const waCard = rpInput.closest("section.card");
const saveWaBtn = Array.from(waCard.querySelectorAll("button")).find((b) => /save/i.test(text(b)));
saveWaBtn.click();
const codeIn = await until(() => $('dialog[open] input[name="code"]'), "setup code unlock dialog");
codeIn.value = "__ENT_CODE__";
codeIn.dispatchEvent(new Event("input", { bubbles: true }));
$('dialog[open] button[type="submit"]').click();
await until(
  () => $('input[name="webauthn_rp_id"]')?.closest("section.card")?.querySelector('.result[data-state="ok"]'),
  "passkey policy saved"
);

// 2. Register a passkey from Enterprise Overview
location.hash = "#enterprise/overview";
const regBtn = await until(
  () => Array.from(document.querySelectorAll("button")).find((b) => /register a passkey/i.test(text(b))),
  "register passkey button"
);
regBtn.click();
const nameField = await until(() => $('input[name="passkey_name"]'), "passkey_name dialog input");
nameField.value = "Hub Browser Key";
nameField.dispatchEvent(new Event("input", { bubbles: true }));
const confirmReg = await until(
  () => Array.from(document.querySelectorAll("dialog[open] button")).find((b) => /register a passkey/i.test(text(b))),
  "confirm register passkey"
);
confirmReg.click();
await until(() => $(".ent__passkey-item") && /Hub Browser Key/.test(text($(".ent__passkey-item"))), "passkey item listed");

// Verify recovery codes notice/modal if shown, close any open dialog
for (const dlg of document.querySelectorAll("dialog[open]")) {
  const closeBtn = Array.from(dlg.querySelectorAll("button")).find((b) => /done|close|ok/i.test(text(b)));
  if (closeBtn) closeBtn.click();
}
return { ok: true, mockCred: localStorage.getItem("__fk_webauthn_mock_v1") };
"""
        )
        # First phase: configure, register passkey, verify listed
        res1 = _drive(
            f"{origin}/setup#enterprise/overview",
            tmp_path,
            script=script.replace("__ORIGIN__", origin).replace("__ADMIN_PW__", ADMIN_PW).replace("__ENT_CODE__", ENT_CODE),
        )
        assert res1 and res1.get("ok") is True and res1.get("mockCred")
    finally:
        running.stop()

    # Phase 2: Start a clean Hub server WITHOUT _WithCookie so the browser performs real sign-in flows
    port2 = [0]

    def _helper2(req: dict) -> dict:
        return setup_helper.handle(req)

    def _open_file2(req: dict):
        r = setup_helper.handle(req)
        fd = r.pop("fd", None)
        return r, (os.fdopen(fd, "rb") if fd is not None else None)

    _helper2.open_file = _open_file2
    page2 = setup_page.SetupPage(
        helper=_helper2,
        hosts=lambda: {"localhost", f"localhost:{port2[0]}", "127.0.0.1", f"127.0.0.1:{port2[0]}"},
    )
    app2 = Starlette(routes=page2.routes())
    running2 = _serve(AsHttps(app2), port2)
    try:
        origin2 = f"http://localhost:{port2[0]}"
        # Update allowed_origins to include origin2 while keeping rp_id="localhost"
        pol = policy.load_policy()
        pol["webauthn"]["allowed_origins"] = [origin2]
        policy.save_policy(pol)

        script2 = (
            PRELUDE
            + f'localStorage.setItem("__fk_webauthn_mock_v1", {res1["mockCred"]!r});\n'
            + WEBAUTHN_SHIM_JS
            + """
const ADMIN_PW = "__ADMIN_PW__";

// 3a. Passwordless "Sign in with passkey"
const pwlessBtn = await until(
  () => Array.from(document.querySelectorAll("button")).find((b) => /sign in with passkey/i.test(text(b))),
  "Sign in with passkey button"
);
pwlessBtn.click();
await until(() => $(".ent__passkey-item") || $('input[name="ent-subtab"]'), "signed in via passkey");

// Sign out via Hub UI button
const signOutBtn = await until(
  () => Array.from(document.querySelectorAll("button")).find((b) => /^sign out$/i.test(text(b))),
  "Sign out button"
);
signOutBtn.click();

// 3b. Password + Passkey 2FA
const userIn = await until(() => $('input[name="username"]'), "username input");
const pwIn = await until(() => $('input[name="password"]'), "password input");
userIn.value = "boss";
userIn.dispatchEvent(new Event("input", { bubbles: true }));
pwIn.value = ADMIN_PW;
pwIn.dispatchEvent(new Event("input", { bubbles: true }));
const signInBtn = Array.from(document.querySelectorAll("button")).find((b) => /^sign in$/i.test(text(b)));
signInBtn.click();

const usePasskeyBtn = await until(
  () => Array.from(document.querySelectorAll("button")).find((b) => /^use passkey$/i.test(text(b))),
  "2FA passkey button"
);
usePasskeyBtn.click();
await until(() => $('input[name="ent-subtab"]'), "signed in via password + passkey 2FA");

// 4. Remove the passkey from Enterprise Overview
location.hash = "#enterprise/overview";
const item = await until(() => $(".ent__passkey-item"), "passkey item to remove");
const remBtn = Array.from(item.querySelectorAll("button")).find((b) => /remove/i.test(text(b)));
remBtn.click();
const confirmRem = await until(
  () => Array.from(document.querySelectorAll("dialog[open] button")).find((b) => /^remove$/i.test(text(b))),
  "confirm remove passkey"
);
confirmRem.click();
await until(() => !$(".ent__passkey-item"), "passkey list empty after removal");
return { ok: true };
"""
        )
        res2 = _drive(
            f"{origin2}/setup#enterprise/overview",
            tmp_path,
            script=script2.replace("__ADMIN_PW__", ADMIN_PW),
        )
        assert res2 == {"ok": True}
    finally:
        running2.stop()
