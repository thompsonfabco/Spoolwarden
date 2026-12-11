"""MR-AT-X0123: the browser's API timeout also covers reading the answer body (RTA-X0123): an answer whose head arrives and
whose body never finishes ends as a timeout, in the Hub page's own request helper and in the shared one. Real Hub page.
Transport controls: a route of the test's own whose body never ends until the request is aborted, and the page's 30 s
request timer shortened to 0.3 s (only the timer that aborts a request)."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls: the stalled body, and the shortened request timer
ARM = """
const realTimeout = window.setTimeout;
window.setTimeout = function (fn, ms, ...rest) { return realTimeout.call(window, fn, ms === 30000 && String(fn).includes("abort") ? 300 : ms, ...rest); };
const wrapped = window.fetch;
window.fetch = function (input, init) {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (!url.pathname.endsWith("/stalled")) return wrapped(input, init);
  const body = new ReadableStream({ start(c) { init.signal.addEventListener("abort", () => c.error(new DOMException("aborted", "AbortError"))); } });
  return Promise.resolve(new Response(body, { status: 200, headers: { "Content-Type": "application/json" } }));
};
"""

# the page script: calls the page's two request helpers on the stalled route; a helper that never ends is reported as hung
DRIVE = """
await pageUp();
const core = await import("/setup/setup_core.js");
const settle = async (run) => {
  const guard = new Promise((done) => setTimeout(() => done({ hung: true }), 5000));
  const call = run().then(() => ({ answered: true }), (e) => ({ timeout: !!e.timeout, message: e.message }));
  return Promise.race([call, guard]);
};
return { page: await settle(() => core.api("stalled")), shared: await settle(() => SW.api("stalled", { timeout: 300 })) };
"""


def test_a_stalled_answer_body_ends_as_a_timeout(hub, tmp_path):
    out = drive(hub, tmp_path, "x0123", DRIVE, ARM)
    assert out["page"] == {"timeout": True, "message": T("common_timeout")}, "the page's own helper did not time out on a stalled body"
    assert out["shared"] == {"timeout": True, "message": T("common_timeout")}, "the shared helper did not time out on a stalled body"
