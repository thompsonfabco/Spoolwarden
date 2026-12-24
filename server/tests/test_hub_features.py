"""The Features section and the shell of the Hub page, in a real headless browser: the four header cells of the features
collection sit on one line, and on a page taller than the window the navigation's background runs the full page height.
Served with the data of test_hub_page_audit.py. The same skip rules as the page audit."""
from __future__ import annotations

from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import _drive, hub  # noqa: F401

PRELUDE = """const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(look, what) { for (let i = 0; i < 100; i++) { const v = look(); if (v) return v; await sleep(100); } throw new Error("waited for " + what); }
const $ = (s, root = document) => root.querySelector(s);
location.hash = "#features";
await until(() => $(".coll--features .coll__item, .coll--features [data-key]"), "the features");
"""


def test_the_four_header_cells_of_the_features_collection_share_one_line(hub, tmp_path):
    page = _drive(hub, tmp_path, PRELUDE + """
const tops = [...document.querySelectorAll('.coll--features .coll__head [role="columnheader"]')].slice(0, 4).map((c) => {
  const r = document.createRange(); r.selectNodeContents(c); const b = r.getBoundingClientRect(); return [c.textContent.trim(), b.top, b.bottom]; });
return tops;
""")
    assert [t[0] for t in page] == ["Feature", "State", "What it does", "Needs"]
    assert max(t[1] for t in page) - min(t[1] for t in page) <= 1 and max(t[2] for t in page) - min(t[2] for t in page) <= 1, page


def test_on_a_page_taller_than_the_window_the_navigation_background_runs_the_page_height(hub, tmp_path):
    page = _drive(hub, tmp_path, PRELUDE + """
const shell = $(".shell"), nav = $(".shell > .nav"), cs = getComputedStyle(shell);
return { tall: document.documentElement.scrollHeight > innerHeight * 1.2, doc: document.documentElement.scrollHeight, shell: shell.getBoundingClientRect().height,
  image: cs.backgroundImage, rail: nav.getBoundingClientRect().width };
""")
    assert page["tall"]
    assert "linear-gradient" in page["image"] and page["shell"] >= page["doc"] - 1, page


def test_breaks_in_the_event_trail_are_listed_and_only_the_shown_code_is_sent(hub, tmp_path):
    page = _drive(hub, tmp_path, """
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(look, what) { for (let i = 0; i < 100; i++) { const v = look(); if (v) return v; await sleep(100); } throw new Error("waited for " + what); }
const log = "       Nothing was changed. Not\\n       explained:\\n"
  + Array.from({ length: 60 }, (_, i) => `         not explained: events ${10 * i + 3} to ${10 * i + 4}; 2026-01-01T00:00:00Z to\\n         2026-01-02T00:00:00Z; link: events are missing`).join("\\n")
  + "\\n       To go on all the same, give the word for exactly this list:\\n         sudo spoolwarden features apply --trail-word 0A1B2-C3D4E\\n";
const real = window.fetch.bind(window), sent = [];
const answer = (body) => Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
window.fetch = (url, opts) => {
  const u = String(url);
  if (u.includes("api/apply?from=")) return answer({ name: "apply", running: false, exit: 1, run: "r", next: log.length, text: u.endsWith("from=0") ? log : "" });
  if (u.endsWith("api/apply") && opts && opts.method === "POST") { sent.push(JSON.parse(opts.body)); return answer({ ok: true }); }
  return real(url, opts);
};
location.hash = "#features";
const items = () => document.querySelectorAll(".features__trail li");
await until(() => items().length, "the list");
const box = document.querySelector(".features__breaks"), input = box.querySelector("input"), button = box.querySelector("button");
const list = box.querySelector(".features__trail");
const seen = { count: items().length, first: items()[0].textContent, scrolls: list.scrollHeight > list.clientHeight };
input.value = "11111-11111"; button.click(); await sleep(300);
seen.wrong = sent.length;
input.value = "0a1b2-c3d4e"; button.click();
const dialog = await until(() => document.querySelector("dialog[open]"), "the question for the setup code");
dialog.querySelector("input").value = "__CODE__";
dialog.querySelector('[data-action="confirm"]').click();
for (let i = 0; i < 40 && !sent.length; i++) await sleep(100);
if (!sent.length) return { stuck: [...document.querySelectorAll("dialog[open], .dialog, .result, [role=status], [role=alert]")].map((e) => e.className + ": " + e.textContent.slice(0, 160)), err: box.textContent.slice(-300), lock: JSON.stringify(window.SW && SW.lock) };
seen.sent = sent[0].trail_word;
return seen;
""")
    assert page.get("count") == 60 and page["first"].startswith("Events 3 to 4 (2026-01-01"), page
    assert page["scrolls"] and page["wrong"] == 0 and page["sent"] == "0A1B2-C3D4E", page
