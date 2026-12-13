"""MR-AT-X0396: while the Hub restarts, the page's job strip says "The Hub is restarting" and asks the Hub's state every
few seconds; after two minutes without an answer it says the restart is taking long (RTA-X0396). With dropped packets a
state request never answers at all, neither with a head nor with a body: the strip must still turn to "taking long", not
wait forever on a request that never ends. Real Hub page and the real job strip.
Transport controls: the state answer says an apply is running; the job route answers once and then refuses the
connection (the Hub went away); from then on every state request hangs (no head, or a head and a body that never ends)
until the page aborts it. The page's 30 s request timer is shortened to 0.3 s, its 2 s restart poll to 0.05 s, and the
page clock runs 100 times faster so the two-minute limit is reached in about 1.2 s."""
from __future__ import annotations

import pytest

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import T, hub  # noqa: F401
from w2c01_lib import drive

# transport controls: a running apply, then the Hub away with every state request hanging; shortened timers, fast clock
ARM = """
const HANG = "__HANG__";
const realTimeout = window.setTimeout;
window.setTimeout = function (fn, ms, ...rest) {
  const f = String(fn);
  const short = ms === 30000 && f.includes("abort") ? 300 : ms === 2000 ? 50 : ms;
  return realTimeout.call(window, fn, short, ...rest);
};
const realNow = Date.now.bind(Date), born = realNow();
Date.now = () => born + (realNow() - born) * 100;
window.__patch["GET /setup/api/state"] = (j) => ({ ...j, apply: { ...(j.apply || {}), name: "apply", running: true } });
let jobPolls = 0;
window.__away = false;
window.__fake["GET /setup/api/job"] = () => {
  if (++jobPolls === 1) return { json: { name: "apply", running: true, exit: null, next: 1, text: "step\\n", version: S.version } };
  window.__away = true;
  return { reject: true };
};
const wrapped = window.fetch;
window.fetch = function (input, init) {
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (!window.__away || url.pathname !== "/setup/api/state") return wrapped(input, init);
  window.__hung = (window.__hung || 0) + 1;
  const signal = init && init.signal;
  const aborted = () => new DOMException("aborted", "AbortError");
  if (HANG === "head") {
    return new Promise((_res, rej) => { if (signal) signal.addEventListener("abort", () => rej(aborted())); });
  }
  const body = new ReadableStream({ start(c) { if (signal) signal.addEventListener("abort", () => c.error(aborted())); } });
  return Promise.resolve(new Response(body, { status: 200, headers: { "Content-Type": "application/json" } }));
};
"""

# the page script: writes down every look of the strip (state and title) until it says the restart is taking long
DRIVE = """
await pageUp();
const strip = await until(() => $("#job"), "the job strip");
const looks = [];
const note = () => {
  const look = [strip.dataset.state || "", $(".job__title", strip).textContent].join("|");
  if (looks[looks.length - 1] !== look) looks.push(look);
};
new MutationObserver(note).observe(strip, { attributes: true, childList: true, subtree: true, characterData: true });
note();
const late = !!(await maybe(() => looks.some((l) => l === "late|" + T("restart_timeout_title")), 80));
return { late, looks, hung: window.__hung || 0, titles: looks.map((l) => l.split("|")[1]) };
"""


@pytest.mark.parametrize("hang", ["head", "body"])
def test_a_restart_whose_state_requests_never_answer_still_says_it_is_taking_long(hub, tmp_path, hang):
    out = drive(hub, tmp_path, f"x0396_{hang}", DRIVE, ARM.replace("__HANG__", hang))
    assert T("restart_title") in out["titles"], "the strip never said the Hub is restarting: " + repr(out)
    assert out["hung"] >= 1, "no state request was left hanging, so the run did not test the fault: " + repr(out)
    assert out["late"], "the strip never said the restart is taking long while every state request hung: " + repr(out)
