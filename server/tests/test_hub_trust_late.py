"""The Hub page when a trust loss comes late: it closes only the trust it is about, and the page does not go on showing one that is gone.

Owns the page's side: the requests that call `fetch` themselves, the question the page asks the Hub after such a loss, and the Hub's own
answer held back on its way to a real browser. The cookies are covered by test_setup_trust_late.py."""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from spoolwarden import trusted
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import ROOT, AsHttps, _serve, hub  # noqa: F401
from w2c01_lib import drive

pytestmark = pytest.mark.browser_audit  # every case but the last drives a headless browser

# the page with a simulated trust: sim.trust is the id the Hub trusts the browser under, null for none
COMMON = r"""
await pageUp();
const core = await import("/setup/setup_core.js"), { loadTrust } = await import("/setup/setup_trust.js");
const sim = { trust: "first", reads: 0 }, locks = [];
// the disposable Hub knows no such trust: the page's other requests carry its code, as if it did
const plain = window.fetch;
window.fetch = (url, init) => {
  if (!sim.trust || init?.method !== "POST" || typeof init.body !== "string") return plain(url, init);
  return plain(url, { ...init, body: JSON.stringify({ ...JSON.parse(init.body), code: "__CODE__" }) });
};
const GONE = { status: 403, json: { error: "trust withdrawn", trust_gone: true } };
window.__fake["GET /setup/api/trust"] = () => { sim.reads++; return { json: { enabled: true, trusted: !!sim.trust, id: sim.trust, name: "fixture", expires: 0 } }; };
await loadTrust();
document.addEventListener("sw:lock", (e) => locks.push(e.detail));
let outcome = null;
const watch = (request) => request.then(() => { outcome = "done"; }, (e) => { outcome = { locked: !!e.locked, gone: !!e.data?.trust_gone }; });
const holdGone = (key) => { window.__fake[key] = () => GONE; window.__hold[key] = []; };
const arrives = async (key) => { (await until(() => window.__hold[key][0], "the request"))(); await until(() => outcome, "its end"); await sleep(400); };
const result = () => ({ lock: SW.lock.state, id: SW.lock.trustId, outcome, locks, prompt: !!$("dialog[open]") });
"""

# each file that sends its own requests: how to make it send one, and the request's key
SENDERS = {
    "backup_download": ('const { download } = await import("/setup/setup_backup.js"); watch(download("late/file", undefined, "x"));', "GET /setup/api/late/file"),
    "storage_csv": ('const { stDownloadCsv } = await import("/setup/setup_storage_csv.js"); watch(stDownloadCsv("late", "x"));', "GET /setup/api/export/late.csv"),
}


@pytest.mark.parametrize("trust", ["newer", "own"])
@pytest.mark.parametrize("sender", list(SENDERS))
def test_a_late_loss_of_a_plain_request_closes_only_its_own_trust(hub, tmp_path, sender, trust):
    send, key = SENDERS[sender]
    page = drive(hub, tmp_path, sender, COMMON + f"const KEY = {json.dumps(key)};\nholdGone(KEY);\n{send}\n" + r"""
await until(() => window.__hold[KEY][0], "the request");
if (NEWER) { sim.trust = null; await loadTrust(); sim.trust = "second"; await loadTrust(); locks.length = 0; } else sim.trust = null;
await arrives(KEY);
return result();
""".replace("NEWER", json.dumps(trust == "newer")))
    if trust == "newer":
        assert page["lock"] == "trusted" and page["id"] == "second" and page["locks"] == [], page
        assert page["outcome"] == {"locked": False, "gone": True}, page
    else:
        assert page["lock"] == "locked" and page["outcome"] == {"locked": True, "gone": True}, page


@pytest.mark.parametrize("hub_says", ["gone", "same", "other", "no answer"])
@pytest.mark.parametrize("sender", ["page", "shared"])
def test_a_loss_of_an_older_grant_asks_the_hub_what_holds_now(hub, tmp_path, sender, hub_says):
    """The request goes out while the page is locked, the trust is read after that, and then the loss arrives."""
    request = 'core.api("late", {})' if sender == "page" else 'SW.api("late", { method: "POST", body: {} })'
    page = drive(hub, tmp_path, "doubt", COMMON + r"""
const KEY = "POST /setup/api/late";
sim.trust = null; await loadTrust();
holdGone(KEY); watch(REQUEST);
await until(() => window.__hold[KEY][0], "the request");
sim.trust = "second"; await loadTrust(); locks.length = 0;
const before = SW.lock.state, reads = sim.reads;
({ gone: () => { sim.trust = null; }, same: () => {}, other: () => { sim.trust = "third"; },
  "no answer": () => { window.__fake["GET /setup/api/trust"] = () => ({ reject: true }); } })[SAYS]();
await arrives(KEY);
return { ...result(), before, asked: sim.reads - reads };
""".replace("REQUEST", request).replace("SAYS", json.dumps(hub_says)))
    assert page["before"] == "trusted" and not page["prompt"], page
    if hub_says == "gone":
        assert page["lock"] == "locked", page
    else:
        assert page["lock"] == "trusted" and page["id"] == ("third" if hub_says == "other" else "second"), page
    assert page["outcome"]["gone"] is True, page
    if hub_says == "same":
        assert page["locks"] == [] and page["asked"] == 1, page


class Hold:
    """Holds the Hub's own answer to the first request marked `?hold=1` until /setup/__release is asked for."""

    def __init__(self, app):
        self.app, self.ready, self.go, self.used = app, None, None, False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        self.ready, self.go = self.ready or asyncio.Event(), self.go or asyncio.Event()
        if scope["path"] in ("/setup/__ready", "/setup/__release"):
            if scope["path"].endswith("ready"):
                await self.ready.wait()
            else:
                self.go.set()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            return await send({"type": "http.response.body", "body": b""})
        if scope.get("query_string") != b"hold=1" or self.used:
            return await self.app(scope, receive, send)
        self.used, answer = True, []

        async def keep(message):
            answer.append(message)
        await self.app(scope, receive, keep)
        self.ready.set()
        await self.go.wait()
        for message in answer:
            await send(message)


def test_the_hubs_own_late_refusal_keeps_the_newer_trust_in_the_browser(hub_app, tmp_path):  # noqa: F811
    running = _serve(AsHttps(Hold(hub_app[0])), hub_app[1])
    try:
        page = drive(running.url + "/setup", tmp_path, "cookie", r"""
await pageUp();
const core = await import("/setup/setup_core.js"), raw = window.fetch.bind(window);
const post = (path, body, more = {}) => raw("/setup/api/" + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), credentials: "same-origin", ...more }).then((r) => r.json());
const status = () => raw("/setup/api/trust").then((r) => r.json());
const grant = async () => { const r = await post("trust", { code: "__CODE__" }); SW.setLock("trusted", { trustId: r.id, until: "" }); await sleep(400); return r.id; };
const first = await grant();
await post("trust/" + first + "/revoke", { code: "__CODE__" }, { credentials: "omit" });      // as from another computer
let marked = false;
window.fetch = (url, init) => raw(!marked && String(url).endsWith("/settings/general") && init?.method === "POST" ? (marked = true, url + "?hold=1") : url, init);
const save = () => core.api("settings/general", { values: { log_level: "info" }, code: core.theCode() });
let late = null;
const sent = save().then(() => { late = "saved"; }, (e) => { late = { locked: !!e.locked, gone: !!e.data?.trust_gone }; });
await raw("/setup/__ready");
const second = await grant();
await raw("/setup/__release"); await sent; await sleep(600);
const held = (await status()).id, lock = SW.lock.state;
const saved = await save().then(() => true, (e) => e.message);
return { first, second, late, held, lock, saved };
""")
    finally:
        running.stop()
    assert page["late"] == {"locked": False, "gone": True} and page["second"] != page["first"], page
    assert page["held"] == page["second"] and page["lock"] == "trusted" and page["saved"] is True, page


def test_every_page_request_that_calls_fetch_itself_names_the_grant_it_was_sent_under():
    """A refusal made without it counts as about the current trust, whatever it was sent under."""
    found = {}
    for file in sorted((ROOT / "server" / "spoolwarden" / "setup_static").glob("setup*.js")):
        calls = re.findall(r"\bhubError\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)", file.read_text(encoding="utf-8"))
        found.update({f"{file.name}: {call}": call for call in calls if "..." not in call and "status, data, sent" not in call})
    assert len(found) >= 9
    assert [where for where, call in found.items() if not call.endswith(", sent)")] == []
