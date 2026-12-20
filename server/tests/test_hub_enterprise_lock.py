"""Enterprise lock/unlock behavior on the real Hub page (SetupPage + PG 18) in headless Chromium."""
from __future__ import annotations

import os

import pytest
from starlette.applications import Starlette

import enterprise_seal
from spoolwarden import helper as setup_helper, setup_page
from spoolwarden.enterprise import sessions, users
from spoolwarden.enterprise.store import break_glass
from test_enterprise_c3_fixes import (  # noqa: F401
    ADMIN_PW,
    CODE as ENT_CODE,
    _multiuser,
    enterprise_env,
)
from test_hub_page_audit import _serve
from test_hub_presets_ui import AsHttps, T, _drive


class _WithCookie:
    """ASGI wrapper injecting a real PG-backed enterprise session cookie into browser requests."""

    def __init__(self, app, cookie_name: str, token: str):
        self.app = app
        self.cookie_name = cookie_name
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.token:
            hdrs = list(scope.get("headers") or [])
            pair = f"{self.cookie_name}={self.token}".encode("latin1")
            out_hdrs = []
            merged = False
            for k, v in hdrs:
                if k.lower() == b"cookie":
                    out_hdrs.append((k, v + b"; " + pair))
                    merged = True
                else:
                    out_hdrs.append((k, v))
            if not merged:
                out_hdrs.append((b"cookie", pair))
            scope = {**scope, "headers": out_hdrs}
        await self.app(scope, receive, send)


def _start_enterprise_hub(mode: str):
    boss = users.create_user("boss", "administrator", password=ADMIN_PW)
    if mode == "non_multiuser":
        _multiuser(multiuser_login=False, mfa_require_admins=False, mfa_require_all_local=False)
    else:
        _multiuser(mfa_require_admins=False, mfa_require_all_local=False)
    tok = ""
    # the legacy file cannot replace an authenticated session.
    if mode in ("unsealed_rc6", "break_glass"):
        tok, _ = enterprise_seal.mint_test_session(
            users.get_user(boss["id"]), kind="browser", auth_method="local", seal=False
        )
    if mode == "break_glass":
        break_glass.set_login_off(reason="locked out", actor="pytest")
    elif mode not in ("non_multiuser", "unsealed_rc6"):
        raise ValueError(f"unknown mode: {mode}")

    port = [0]

    def _helper(req: dict) -> dict:
        return setup_helper.handle(req)

    def _open_file(req: dict):
        r = setup_helper.handle(req)
        fd = r.pop("fd", None)
        return r, (os.fdopen(fd, "rb") if fd is not None else None)

    _helper.open_file = _open_file
    page = setup_page.SetupPage(helper=_helper, hosts=lambda: {"127.0.0.1", f"127.0.0.1:{port[0]}"})
    app = Starlette(routes=page.routes())
    if tok:
        app = _WithCookie(app, sessions.SESSION_COOKIE, tok)
    return _serve(AsHttps(app), port)


PRELUDE = """const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(look, what) {
  for (let i = 0; i < 300; i++) {
    const v = look();
    if (v) return v;
    await sleep(100);
  }
  // Never dump a sign-in form, input values, query string or page text.
  const nav = performance.getEntriesByType("navigation")[0];
  const panel = document.querySelector(".ent__panel");
  const selected = document.querySelector('input[name="ent-subtab"]:checked');
  throw new Error("waited for " + what + "; " + JSON.stringify({
    ready: document.readyState, status: nav?.responseStatus, setup: location.pathname === "/setup",
    main: !!document.querySelector("main"), shell: !!globalThis.SW, panel: !!panel,
    selected: selected && ["users","overview","sso","certs","activity"].includes(selected.value)
      ? selected.value : null,
    skeleton: !!panel?.querySelector(".skeleton__line"),
    busy: !!document.querySelector('main [aria-busy="true"]:not(button)'),
    banner: !!panel?.querySelector(".banner--info button"), card: !!panel?.querySelector("section.card"),
    rp: !!document.querySelector('input[name="webauthn_rp_id"]'),
    failedResources: performance.getEntriesByType("resource").filter(e => e.responseStatus >= 400)
      .map(e => e.responseStatus).slice(-8)
  }));
}
const $ = (s, root = document) => root.querySelector(s);
const text = (el) => (el ? el.textContent.trim().replace(/\\s+/g, " ") : null);
const shown = (el) => !!el && el.getClientRects().length > 0;
"""


@pytest.mark.parametrize("mode", ["unsealed_rc6", "break_glass", "non_multiuser"])
def test_enterprise_tabs_locked_unlock_dialog_and_lock_now(enterprise_env, tmp_path, mode):
    running = _start_enterprise_hub(mode)
    try:
        script = (
            PRELUDE
            + """
const allLocked = __ALL_LOCKED__;
const tabs = ["users", "overview", "sso", "certs", "activity"];
const lockedTabs = {};
for (const tab of tabs) {
  const prevPanel = $(".ent__panel");
  const needsBanner = allLocked || tab === "users" || tab === "overview" || tab === "certs";
  location.hash = "#enterprise/" + tab;
  await until(
    () =>
      $(".ent__panel") &&
      $(".ent__panel") !== prevPanel &&
      $('input[name="ent-subtab"][value="' + tab + '"]:checked') &&
      !$(".ent__panel .skeleton__line") &&
      !$('main [aria-busy="true"]:not(button)') &&
      (needsBanner ? $(".ent__panel .banner--info button") : $(".ent__panel section.card")),
    "locked " + tab
  );
  lockedTabs[tab] = {
    lockState: SW.lock && SW.lock.state,
    hasBanner: !!$(".ent__panel .banner--info"),
    bannerText: text($(".ent__panel .banner--info .banner__text")),
    unlockBtn: shown($(".ent__panel .banner--info button")),
    unlockBtnText: text($(".ent__panel .banner--info button")),
    skeletons: document.querySelectorAll(".ent__panel .skeleton__line").length,
    busy: document.querySelectorAll('main [aria-busy="true"]:not(button)').length,
  };
}

const prevPanel = $(".ent__panel");
location.hash = "#enterprise/users";
await until(
  () =>
    $(".ent__panel") &&
    $(".ent__panel") !== prevPanel &&
    $('input[name="ent-subtab"][value="users"]:checked') &&
    $(".ent__panel .banner--info button") &&
    !$(".ent__panel .skeleton__line"),
  "users unlock button"
);
$(".ent__panel .banner--info button").click();
const codeInput = await until(() => $('dialog[open] input[name="code"]'), "unlock dialog input");
codeInput.value = "__ENT_CODE__";
codeInput.dispatchEvent(new Event("input", { bubbles: true }));
$('dialog[open] button[type="submit"]').click();

await until(
  () => SW.lock && SW.lock.state === "unlocked" && $(".ent__panel table.table") && !$(".ent__panel .banner--info"),
  "unlocked users table"
);
const unlocked = {
  lockState: SW.lock && SW.lock.state,
  tableText: text($(".ent__panel table.table")),
  hasButtons: document.querySelectorAll(".ent__panel button").length > 0,
  bannerShown: !!$(".ent__panel .banner--info"),
};

const lockUsersChip = await until(() => $('button.chip--lock[data-state="unlocked"]'), "unlocked users lock chip");
lockUsersChip.click();
const lockUsersNowBtn = await until(() => $('dialog[open] button[type="submit"]'), "lock now users confirm button");
const lockUsersNowLabel = text(lockUsersNowBtn);
lockUsersNowBtn.click();

await until(
  () =>
    SW.lock &&
    SW.lock.state === "locked" &&
    $(".ent__panel .banner--info") &&
    !$(".ent__panel section.card") &&
    !$(".ent__panel table.table"),
  "re-locked users panel"
);
const relockedUsers = {
  lockState: SW.lock && SW.lock.state,
  lockNowLabel: lockUsersNowLabel,
  bannerText: text($(".ent__panel .banner--info .banner__text")),
  tableShown: !!$(".ent__panel table.table"),
  panelText: text($(".ent__panel")),
};

$(".ent__panel .banner--info button").click();
const codeInput2 = await until(() => $('dialog[open] input[name="code"]'), "re-unlock dialog input");
codeInput2.value = "__ENT_CODE__";
codeInput2.dispatchEvent(new Event("input", { bubbles: true }));
$('dialog[open] button[type="submit"]').click();
await until(
  () => SW.lock && SW.lock.state === "unlocked" && $(".ent__panel table.table") && !$(".ent__panel .banner--info"),
  "re-unlocked users table"
);

const prevOv = $(".ent__panel");
location.hash = "#enterprise/overview";
await until(
  () =>
    $(".ent__panel") &&
    $(".ent__panel") !== prevOv &&
    $('input[name="ent-subtab"][value="overview"]:checked') &&
    !$(".ent__panel .skeleton__line") &&
    $(".ent__panel section.card") &&
    !$(".ent__panel .banner--info"),
  "unlocked overview"
);
const unlockedOverview = {
  lockState: SW.lock && SW.lock.state,
  hasBanner: !!$(".ent__panel .banner--info"),
  hasCard: !!$(".ent__panel section.card"),
};

const prevCerts = $(".ent__panel");
location.hash = "#enterprise/certs";
await until(
  () =>
    $(".ent__panel") &&
    $(".ent__panel") !== prevCerts &&
    $('input[name="ent-subtab"][value="certs"]:checked') &&
    !$(".ent__panel .skeleton__line") &&
    $(".ent__panel section.card") &&
    !$(".ent__panel .banner--info"),
  "unlocked certs"
);
const unlockedCerts = {
  lockState: SW.lock && SW.lock.state,
  hasBanner: !!$(".ent__panel .banner--info"),
  hasCard: !!$(".ent__panel section.card"),
};

const lockChip = await until(() => $('button.chip--lock[data-state="unlocked"]'), "unlocked lock chip");
lockChip.click();
const lockNowBtn = await until(() => $('dialog[open] button[type="submit"]'), "lock now confirm button");
const lockNowLabel = text(lockNowBtn);
lockNowBtn.click();

await until(
  () =>
    SW.lock &&
    SW.lock.state === "locked" &&
    $(".ent__panel .banner--info") &&
    !$(".ent__panel section.card") &&
    !$(".ent__panel table.table"),
  "re-locked certs panel"
);
const relocked = {
  lockState: SW.lock && SW.lock.state,
  lockNowLabel,
  bannerText: text($(".ent__panel .banner--info .banner__text")),
  hasCard: !!$(".ent__panel section.card"),
  tableShown: !!$(".ent__panel table.table"),
  panelText: text($(".ent__panel")),
};
return { lockedTabs, unlocked, relockedUsers, unlockedOverview, unlockedCerts, relocked };
"""
        ).replace("__ENT_CODE__", ENT_CODE).replace(
            "__ALL_LOCKED__", "true" if mode == "non_multiuser" else "false"
        )
        out = _drive(running.url + "/setup", tmp_path, script)
    finally:
        running.stop()

    for tab, info in out["lockedTabs"].items():
        assert info["lockState"] == "locked", (tab, info)
        assert info["skeletons"] == 0, (tab, info)
        assert info["busy"] == 0, (tab, info)
        if mode == "non_multiuser" or tab in ("users", "overview", "certs"):
            assert info["hasBanner"] is True, (tab, info)
            assert info["bannerText"] == T("lock_hidden_note"), (tab, info)
            assert info["unlockBtn"] is True, (tab, info)
            assert info["unlockBtnText"] == T("common_unlock_to_show"), (tab, info)
        else:
            assert info["hasBanner"] is False, (tab, info)

    unlocked = out["unlocked"]
    assert unlocked["lockState"] == "unlocked"
    assert unlocked["bannerShown"] is False
    assert unlocked["hasButtons"] is True
    assert "boss" in unlocked["tableText"]

    relocked_users = out["relockedUsers"]
    assert relocked_users["lockState"] == "locked"
    assert relocked_users["lockNowLabel"] == T("lock_now")
    assert relocked_users["bannerText"] == T("lock_hidden_note")
    assert relocked_users["tableShown"] is False
    assert "boss" not in relocked_users["panelText"]

    assert out["unlockedOverview"]["lockState"] == "unlocked"
    assert out["unlockedOverview"]["hasBanner"] is False
    assert out["unlockedOverview"]["hasCard"] is True

    assert out["unlockedCerts"]["lockState"] == "unlocked"
    assert out["unlockedCerts"]["hasBanner"] is False
    assert out["unlockedCerts"]["hasCard"] is True

    relocked = out["relocked"]
    assert relocked["lockState"] == "locked"
    assert relocked["lockNowLabel"] == T("lock_now")
    assert relocked["bannerText"] == T("lock_hidden_note")
    assert relocked["hasCard"] is False
    assert relocked["tableShown"] is False
    assert "boss" not in relocked["panelText"]


@pytest.mark.parametrize("mode", ["unsealed_rc6", "break_glass", "non_multiuser"])
def test_enterprise_stale_wrong_code_refresh_recovers_to_locked(enterprise_env, tmp_path, mode):
    running = _start_enterprise_hub(mode)
    try:
        script = (
            PRELUDE
            + """
location.hash = "#enterprise/users";
await until(() => $('input[name="ent-subtab"][value="users"]:checked') &&
  $(".ent__panel .banner--info button"), "initial locked users");
SW.setLock("unlocked", { code: "00000000" });
await refresh();
await until(
  () => SW.lock && SW.lock.state === "locked" && $(".ent__panel .banner--info button"),
  "recovered locked state after stale wrong code"
);
const recovered = {
  lockState: SW.lock && SW.lock.state,
  bannerText: text($(".ent__panel .banner--info .banner__text")),
  mainText: text($("main")),
};

$(".ent__panel .banner--info button").click();
const codeInput = await until(() => $('dialog[open] input[name="code"]'), "unlock dialog after recovery");
codeInput.value = "__ENT_CODE__";
codeInput.dispatchEvent(new Event("input", { bubbles: true }));
$('dialog[open] button[type="submit"]').click();
await until(() => SW.lock && SW.lock.state === "unlocked" && $(".ent__panel table.table"), "usable shell after recovery");
const unlockedAfter = {
  lockState: SW.lock && SW.lock.state,
  tableText: text($(".ent__panel table.table")),
};

const origFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
  const url = typeof input === "string" ? input : (input && input.url) || "";
  if (url.endsWith("/setup/api/state")) {
    return new Response(JSON.stringify({ message: "db down" }), {
      status: 503,
      headers: { "Content-Type": "application/json" },
    });
  }
  return origFetch(input, init);
};
try {
  await refresh();
} finally {
  window.fetch = origFetch;
}
const state503 = {
  hubState: hubName && hubName.parentElement && hubName.parentElement.dataset.state,
  hasTable: !!$(".ent__panel table.table"),
  mainText: text($("main")),
};
return { recovered, unlockedAfter, state503 };
"""
        ).replace("__ENT_CODE__", ENT_CODE)
        out = _drive(running.url + "/setup", tmp_path, script)
    finally:
        running.stop()

    rec = out["recovered"]
    assert rec["lockState"] == "locked"
    assert rec["bannerText"] == T("lock_hidden_note")
    assert T("overview_error") not in rec["mainText"]
    assert "Could not check the Hub" not in rec["mainText"]

    assert out["unlockedAfter"]["lockState"] == "unlocked"
    assert "boss" in out["unlockedAfter"]["tableText"]

    s503 = out["state503"]
    assert s503["hubState"] == "error"
    assert s503["hasTable"] is False
    assert T("overview_error").split("{reason}")[0].strip() in s503["mainText"]
