"""MR-AT-X0334: when the Hub's database comes back the screen reads its data again, and the database banner does not stack on the offline banner (RTA-X0334). The web app of the test fixtures of test_web_app_audit.py in a headless Chromium. The page's own controls are pressed; the transport
controls are those of w2c01_init.js (watch, hold, fake or patch a request).
The probe route and one page read answer 503 ent_db_unavailable, or the probe is out of reach, as the test says."""
from __future__ import annotations

import pytest

from test_web_app_audit import served_web  # noqa: F401  (the fixture)
from w3c01c_lib import drive_web

ARM_DB = """
window.__db = "up";
window.__fake["GET /intake/api/vendors"] = () => (window.__db === "down" ? { status: 503, json: { error: "ent_db_unavailable", message: "The database is down." } } : null);
window.__fake["GET /intake/api/storage"] = () => (window.__db === "down" ? { status: 503, json: { error: "ent_db_unavailable", message: "The database is down." } } : null);
"""  # transport control: the probe route and one page read answer 503 ent_db_unavailable until the test says the database is back

DRIVE_DB_BACK = """
location.hash = "#spools";
await until(() => $(".spools__results"), "the spools screen");
window.__db = "down";
api("storage").catch(() => {});
await until(() => $(".ent-db-banner"), "the database banner");
window.__db = "up";
const before = window.__calls.length;
$('.ent-db-banner [data-action="try-now"]').click();
await until(() => !$(".ent-db-banner"), "the banner to go");
await sleep(800);
const after = window.__calls.slice(before).map((c) => c.key).filter((k) => !k.includes("/api/vendors"));
return { after };
"""  # page script: the database banner, the database back, Try now; the requests the page sends besides the probe

TRACK = """
window.__edges = [];
window.__pending = new Set();
window.__edge = (what, id, status) => {
  if (window.__edges.length < 60) window.__edges.push([Math.round(performance.now()), what, id, status,
    window.__pending.size, document.querySelectorAll(".offline-banner").length, document.querySelectorAll(".ent-db-banner").length]);
};
const originalFetch = window.fetch;
window.fetch = function (...args) {
  const p = originalFetch.apply(this, args);
  const id = window.__calls.length;
  const call = window.__calls[id - 1];
  if (call.key.startsWith("GET /intake/api/")) {
    window.__pending.add(id);
    window.__edge(call.key.split("/")[3], id, call.answer);
    const settle = status => { window.__pending.delete(id); window.__edge("settled", id, status); };
    p.then(r => settle(r.status), () => settle("rejected"));
  }
  return p;
};
new MutationObserver(records => {
  for (const r of records) for (const key of ["addedNodes", "removedNodes"]) {
    for (const node of r[key]) if (node.nodeType === 1 && node.matches(".offline-banner,.ent-db-banner"))
      window.__edge(key, 0, node.matches(".offline-banner") ? "offline" : "db");
  }
}).observe(document, { childList: true, subtree: true });
"""  # transport control: the page's reads still open (__pending) and a trace of them and of the banners

ARM_STACK = TRACK + """
window.__mode = "up";
window.__fake["GET /intake/api/vendors"] = () => (window.__mode === "down" ? { reject: true } : null);
window.__fake["GET /intake/api/storage"] = () => (window.__mode === "db" ? { status: 503, json: { error: "ent_db_unavailable", message: "The database is down." } } : null);
"""  # transport controls: the Hub is out of reach, then it answers a request with its database error

DRIVE_STACK = """
try {
await until(() => $(".add__bar") && !window.__pending.size, "the Add spools screen and settled startup requests");
window.__edge("arm", 0, "down");
window.__mode = "down";
api("vendors").catch(() => {});
await until(() => $(".offline-banner"), "the offline banner");
window.__edge("confirmed", 0, "offline");
window.__mode = "db";
await api("storage").catch(() => {});
await sleep(800);
return { edges: window.__edges, offline: $$(".offline-banner").length, db: $$(".ent-db-banner").length };
} catch (e) { throw new Error(e.message + " | edges=" + JSON.stringify(window.__edges)); }
"""  # page script: the offline banner, then a database error answer; the banners the page shows

@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_the_screen_reads_its_data_again_when_the_database_is_back(served_web, tmp_path):
    out = drive_web(served_web.url, tmp_path, DRIVE_DB_BACK, ARM_DB)
    assert out["after"], "nothing was read again after the database came back: " + str(out)


@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_database_error_does_not_stack_on_the_offline_banner(served_web, tmp_path):
    out = drive_web(served_web.url, tmp_path, DRIVE_STACK, ARM_STACK)
    edges = out.pop("edges")
    print("BANNER TRACE", edges)
    assert out == {"offline": 0, "db": 1}, out



ARM_BUSY = TRACK + """
window.__fake["GET /intake/api/storage"] = () => ({ status: 503, json: { error: "ent_db_unavailable", reason: "__REASON__", message: "Busy." } });
"""  # transport control: one page read answers 503 ent_db_unavailable with a busy reason

DRIVE_BUSY = """
await until(() => $(".add__bar") && !window.__pending.size, "the Add spools screen and settled startup requests");
api("storage").catch(() => {});
await until(() => $(".ent-db-banner"), "the database banner");
return { text: $(".ent-db-banner").textContent, busy: SW.t("ent_db_busy") };
"""  # page script: the database banner's words for a busy answer


@pytest.mark.parametrize("reason", ["pool_exhausted", "conflict"])
@pytest.mark.parametrize("served_web", ["waiting"], indirect=True)
def test_a_busy_database_banner_says_busy(served_web, tmp_path, reason):
    out = drive_web(served_web.url, tmp_path, DRIVE_BUSY, ARM_BUSY.replace("__REASON__", reason))
    assert out["busy"] in out["text"], out
