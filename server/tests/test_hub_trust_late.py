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


# every late answer and the new grant ("grant") in every order; ANSWERS is what the held read of the trust does
ORDERS = r"""
const READ = "GET /setup/api/trust", names = ["read", "refusal", "success", "grant"].filter((n) => NEW || n !== "grant");
const orders = (left) => left.length ? left.flatMap((n) => orders(left.filter((o) => o !== n)).map((rest) => [n, ...rest])) : [[]];
const trustNow = window.__fake[READ], ran = [];
window.__fake["POST /setup/api/late"] = () => GONE;
window.__fake["POST /setup/api/fine"] = () => ({ json: { ok: true } });
for (const [i, order] of orders(names).entries()) {
  sim.trust = null; await loadTrust(); sim.trust = "old" + i; await loadTrust();
  const release = {}, done = {};
  const send = async (name, key, run) => {
    window.__hold[key] = [];
    done[name] = run();
    release[name] = await until(() => window.__hold[key][0], name);
    delete window.__hold[key];                     // later requests of the same kind are answered at once
  };
  if (!ANSWERS) window.__fake[READ] = () => { sim.reads++; return { status: 502, json: { error: "no answer" } }; };
  await send("read", READ, () => loadTrust());
  window.__fake[READ] = trustNow;
  await send("success", "POST /setup/api/fine", () => core.api("fine", {}));
  await send("refusal", "POST /setup/api/late", () => core.api("late", {}).catch((e) => e));
  if (!NEW) sim.trust = null;
  let again = null;
  locks.length = 0;
  for (const name of order) {
    if (name === "grant") {                        // as the unlock dialog does after a new grant
      sim.trust = "new" + i; SW.setLock("trusted", { trustId: sim.trust, until: "" }); locks.length = 0;
    } else {
      const before = sim.reads, after = order.indexOf("grant") < order.indexOf(name);
      release[name](); await done[name];
      if (name === "read" && NEW && after) again = sim.reads > before;
    }
    await sleep(60);
  }
  await sleep(200);
  ran.push({ order: order.join(" "), lock: SW.lock.state, id: SW.lock.trustId, want: "new" + i, locks: locks.filter((l) => l === "locked").length, again });
}
return ran;
"""


@pytest.mark.parametrize("answers", [True, False], ids=["read answers", "read fails"])
def test_late_answers_in_any_order_leave_the_newer_grant(hub, tmp_path, answers):
    """The page's own read of the trust, a refusal and a success, all sent under the older trust."""
    ran = drive(hub, tmp_path, "orders", COMMON + ORDERS.replace("NEW", "true").replace("ANSWERS", json.dumps(answers)))
    assert len(ran) == 24
    assert [r for r in ran if r["lock"] != "trusted" or r["id"] != r["want"] or r["locks"] or r["again"] is False] == []


def test_late_answers_in_any_order_leave_a_page_whose_trust_is_gone_locked(hub, tmp_path):
    ran = drive(hub, tmp_path, "gone", COMMON + ORDERS.replace("NEW", "false").replace("ANSWERS", "true"))
    assert len(ran) == 6
    assert [r for r in ran if r["lock"] != "locked"] == []


@pytest.mark.parametrize("when", ["older", "current"])
def test_a_late_call_for_the_code_locks_only_the_grant_it_was_sent_under(hub, tmp_path, when):
    """A refusal that asks for the code without naming a trust loss, as a protected read gets it."""
    page = drive(hub, tmp_path, "needcode", COMMON + r"""
const KEY = "POST /setup/api/late";
window.__fake[KEY] = () => ({ status: 401, json: { error: "needs the setup code", field: "code" } });
window.__hold[KEY] = [];
watch(core.api("late", {}));
await until(() => window.__hold[KEY][0], "the request");
if (OLDER) { sim.trust = "second"; SW.setLock("trusted", { trustId: sim.trust, until: "" }); }
await arrives(KEY);
return result();
""".replace("OLDER", json.dumps(when == "older")))
    assert page["outcome"] == {"locked": when == "current", "gone": False}, page
    assert page["lock"] == "trusted", page      # the request itself never locks; what caught it does, on `locked`


class Hold:
    """Holds the first request marked `?hold=1` twice: before the Hub sees it, until /setup/__process is asked for, and then
    the Hub's own answer, until /setup/__release. /setup/__arrived and /setup/__ready wait for the two stops."""

    def __init__(self, app):
        self.app, self.used = app, False
        self.stops = None      # name of a stop -> the event that says it was reached or may be passed

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        self.stops = self.stops or {name: asyncio.Event() for name in ("arrived", "process", "ready", "release")}
        asked = scope["path"].removeprefix("/setup/__")
        if asked in self.stops:
            if asked in ("arrived", "ready"):
                await self.stops[asked].wait()
            else:
                self.stops[asked].set()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            return await send({"type": "http.response.body", "body": b""})
        if scope.get("query_string") != b"hold=1" or self.used:
            return await self.app(scope, receive, send)
        self.used, answer = True, []

        async def keep(message):
            answer.append(message)
        self.stops["arrived"].set()
        await self.stops["process"].wait()
        await self.app(scope, receive, keep)
        self.stops["ready"].set()
        await self.stops["release"].wait()
        for message in answer:
            await send(message)


@pytest.mark.parametrize("answer", ["refusal", "success"])
def test_the_hubs_own_late_answer_keeps_the_newer_trust_in_the_browser(hub_app, tmp_path, answer):  # noqa: F811
    running = _serve(AsHttps(Hold(hub_app[0])), hub_app[1])
    try:
        page = drive(running.url + "/setup", tmp_path, "cookie", r"""
await pageUp();
const core = await import("/setup/setup_core.js"), raw = window.fetch.bind(window);
const post = (path, body, more = {}) => raw("/setup/api/" + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), credentials: "same-origin", ...more }).then((r) => r.json());
const status = () => raw("/setup/api/trust").then((r) => r.json());
const grant = async () => { const r = await post("trust", { code: "__CODE__" }); SW.setLock("trusted", { trustId: r.id, until: "" }); await sleep(400); return r.id; };
const first = await grant();
const revoke = () => post("trust/" + first + "/revoke", { code: "__CODE__" }, { credentials: "omit" });    // as from another computer
let marked = false;
window.fetch = (url, init) => raw(!marked && String(url).endsWith("/settings/general") && init?.method === "POST" ? (marked = true, url + "?hold=1") : url, init);
const save = () => core.api("settings/general", { values: { log_level: "info" }, code: core.theCode() });
let late = null;
const sent = save().then(() => { late = "saved"; }, (e) => { late = { locked: !!e.locked, gone: !!e.data?.trust_gone }; });
await raw("/setup/__arrived");                       // it left under the first trust: only now may that one go
if (REFUSED) await revoke();                         // before the Hub looks at it: it refuses
await raw("/setup/__process"); await raw("/setup/__ready");
if (!REFUSED) await revoke();                        // after the Hub has answered with success, before the answer arrives
const second = await grant();
await raw("/setup/__release"); await sent; await sleep(600);
const held = (await status()).id, lock = SW.lock.state;
const saved = await save().then(() => true, (e) => e.message);
return { first, second, late, held, lock, saved };
""".replace("REFUSED", json.dumps(answer == "refusal")))
    finally:
        running.stop()
    assert page["late"] == ({"locked": False, "gone": True} if answer == "refusal" else "saved") and page["second"] != page["first"], page
    assert page["held"] == page["second"] and page["lock"] == "trusted" and page["saved"] is True, page


def test_every_page_request_that_calls_fetch_itself_names_the_grant_it_was_sent_under():
    """A refusal made without it counts as about the current trust, whatever it was sent under."""
    found = {}
    for file in sorted((ROOT / "server" / "spoolwarden" / "setup_static").glob("setup*.js")):
        calls = re.findall(r"\bhubError\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)", file.read_text(encoding="utf-8"))
        found.update({f"{file.name}: {call}": call for call in calls if "..." not in call and "status, data, sent" not in call})
    assert len(found) >= 9
    assert [where for where, call in found.items() if not call.endswith(", sent)")] == []
