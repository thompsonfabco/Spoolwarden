"""Enterprise lock/unlock behavior on the Hub page (#enterprise/overview and #enterprise/users) in headless Chromium."""
from __future__ import annotations

import json

import pytest

from test_hub_page_audit import _serve, hub_app  # noqa: F401
from test_hub_presets_ui import AsHttps, T, _drive
from test_setup_page import CODE


class StubHub:
    """ASGI wrapper enabling the enterprise module and serving locked/unlocked responses for enterprise panels."""

    def __init__(self, app, locked_status: int = 403):
        self.app = app
        self.locked_status = locked_status

    async def _reply(self, send, status: int, body: dict):
        data = json.dumps(body).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())],
        })
        await send({"type": "http.response.body", "body": data})

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/setup/api/"):
            return await self.app(scope, receive, send)
        name = path[len("/setup/api/"):]
        if name == "state":
            chunks, status = [], 200

            async def capture(msg):
                nonlocal status
                if msg["type"] == "http.response.start":
                    status = msg["status"]
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body", b""))

            await self.app(scope, receive, capture)
            data = json.loads(b"".join(chunks))
            mods = [m for m in (data.get("modules") or []) if m.get("name") != "enterprise"]
            mods.append({"name": "enterprise", "on": True})
            data["modules"] = mods
            return await self._reply(send, status, data)

        if not name.startswith("enterprise/"):
            return await self.app(scope, receive, send)

        hdrs = {k.decode("latin1").lower(): v.decode("latin1") for k, v in (scope.get("headers") or [])}
        has_code = hdrs.get("x-setup-code", "").strip() == CODE

        if name == "enterprise/overview":
            db_summary = {
                "connected": True,
                "mode": "local",
                "pg_major": 16,
                "schema_version": 12,
                "pool_used": 2,
                "pool_max": 10,
                "spool_backlog": 3,
            }
            if not has_code:
                return await self._reply(send, 200, {
                    "counts_locked": True,
                    "toggles": {},
                    "policy": {},
                    "database": db_summary,
                })
            return await self._reply(send, 200, {
                "counts_locked": False,
                "toggles": {"multiuser_login": True},
                "policy": {"sessions": {"max_sessions": 5}},
                "database": db_summary,
            })

        if not has_code:
            return await self._reply(send, self.locked_status, {"error": "Setup code required", "field": "code"})

        if name == "enterprise/users":
            return await self._reply(send, 200, {
                "users": [{
                    "id": "u1",
                    "username": "alice_ent",
                    "display_name": "Alice Ent",
                    "role": "administrator",
                    "source": "local",
                    "active": True,
                }],
            })
        if name == "enterprise/roles":
            return await self._reply(send, 200, {
                "roles": [],
                "builtin_roles": {"administrator": {"name": "Administrator", "sections": {}, "functions": {}}},
                "sections": {},
            })
        if name == "enterprise/service-accounts":
            return await self._reply(send, 200, {"accounts": []})
        return await self.app(scope, receive, send)


PRELUDE = """const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(look, what) {
  for (let i = 0; i < 300; i++) {
    const v = look();
    if (v) return v;
    await sleep(100);
  }
  throw new Error("waited for " + what + "; the page shows: " + document.querySelector("main").innerText.slice(0, 300));
}
const $ = (s, root = document) => root.querySelector(s);
const text = (el) => (el ? el.textContent.trim().replace(/\\s+/g, " ") : null);
const shown = (el) => !!el && el.getClientRects().length > 0;
"""


def test_enterprise_overview_locked_then_unlocks(hub_app, tmp_path):
    running = _serve(AsHttps(StubHub(hub_app[0])), hub_app[1])
    try:
        out = _drive(running.url + "/setup", tmp_path, PRELUDE + """
location.hash = "#enterprise/overview";
await until(() => $(".ent__panel .banner--info") && !$(".ent__panel .skeleton__line") && !$('main [aria-busy="true"]:not(button)'), "locked overview");
const locked = {
  lockState: SW.lock && SW.lock.state,
  bannerText: text($(".ent__panel .banner--info .banner__text")),
  unlockBtn: shown($(".ent__panel .banner--info button")),
  unlockBtnText: text($(".ent__panel .banner--info button")),
  skeletons: document.querySelectorAll(".ent__panel .skeleton__line").length,
  busy: document.querySelectorAll('main [aria-busy="true"]:not(button)').length,
  kvShown: !!$(".ent__panel dl.kv"),
  kvText: text($(".ent__panel dl.kv")),
  panelText: text($(".ent__panel")),
};
SW.setLock("unlocked", { code: "__CODE__" });
await until(() => $(".ent__panel dl.kv") && !$(".ent__panel .banner--info"), "unlocked overview");
const unlocked = {
  lockState: SW.lock && SW.lock.state,
  kvText: text($(".ent__panel")),
  bannerShown: !!$(".ent__panel .banner--info"),
};
return { locked, unlocked };
""")
    finally:
        running.stop()

    locked = out["locked"]
    assert locked["lockState"] == "locked"
    assert locked["bannerText"] == T("lock_hidden_note")
    assert locked["unlockBtn"] is True
    assert locked["unlockBtnText"] == T("common_unlock_to_show")
    assert locked["skeletons"] == 0
    assert locked["busy"] == 0
    assert locked["kvShown"] is True
    assert "Users" not in locked["kvText"]
    assert "Sessions" not in locked["kvText"]
    assert "0 / 0 / 0" not in locked["panelText"]

    unlocked = out["unlocked"]
    assert unlocked["lockState"] == "unlocked"
    assert unlocked["bannerShown"] is False
    assert "12" in unlocked["kvText"] and "3" in unlocked["kvText"]


@pytest.mark.parametrize("locked_status", [403, 401])
def test_enterprise_users_locked_then_unlocks(hub_app, tmp_path, locked_status):
    running = _serve(AsHttps(StubHub(hub_app[0], locked_status=locked_status)), hub_app[1])
    try:
        out = _drive(running.url + "/setup", tmp_path, PRELUDE + """
location.hash = "#enterprise/users";
await until(() => $(".ent__panel .banner--info") && !$(".ent__panel .skeleton__line") && !$('main [aria-busy="true"]:not(button)'), "locked users");
const locked = {
  lockState: SW.lock && SW.lock.state,
  bannerText: text($(".ent__panel .banner--info .banner__text")),
  unlockBtn: shown($(".ent__panel .banner--info button")),
  unlockBtnText: text($(".ent__panel .banner--info button")),
  skeletons: document.querySelectorAll(".ent__panel .skeleton__line").length,
  busy: document.querySelectorAll('main [aria-busy="true"]:not(button)').length,
  tableShown: !!$(".ent__panel table.table"),
  panelText: text($(".ent__panel")),
};
SW.setLock("unlocked", { code: "__CODE__" });
await until(() => $(".ent__panel table.table") && !$(".ent__panel .banner--info"), "unlocked users");
const unlocked = {
  lockState: SW.lock && SW.lock.state,
  tableText: text($(".ent__panel table.table")),
  bannerShown: !!$(".ent__panel .banner--info"),
};
return { locked, unlocked };
""")
    finally:
        running.stop()

    locked = out["locked"]
    assert locked["lockState"] == "locked"
    assert locked["bannerText"] == T("lock_hidden_note")
    assert locked["unlockBtn"] is True
    assert locked["unlockBtnText"] == T("common_unlock_to_show")
    assert locked["skeletons"] == 0
    assert locked["busy"] == 0
    assert locked["tableShown"] is False
    assert "0 / 0 / 0" not in locked["panelText"]

    unlocked = out["unlocked"]
    assert unlocked["lockState"] == "unlocked"
    assert unlocked["bannerShown"] is False
    assert "alice_ent" in unlocked["tableText"]
    assert "Alice Ent" in unlocked["tableText"]
