"""MR-AT-X0158 (phone web app): the Slicer presets screen shows the sync PC's failure that the Hub reports in its preset
status (`pc_failure`: class, text, at), in the bad colour, with the time when the PC reported it and without one when the
Hub flagged it itself (`at` null), and shows nothing when there is no failure (RTA-X0158). Real phone web app page on a
test Hub with a fake inventory. Transport control: the preset status answer with `pc_failure` set or removed."""
from __future__ import annotations

import pytest

from test_hub_presets_ui import T
from test_web_app_audit import _drive, served_web  # noqa: F401

# transport control: the real preset status answer with `pc_failure` replaced by the test's own (FAILURE: JSON or "none")
ARM = """
const FAILURE = __FAILURE__;
const realFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
  const r = await realFetch(input, init);
  const url = new URL(typeof input === "string" ? input : input.url, location.href);
  if (!url.pathname.endsWith("/api/presets")) return r;
  const j = await r.clone().json();
  delete j.pc_failure;
  if (FAILURE !== "none") j.pc_failure = FAILURE;
  return new Response(JSON.stringify(j), { status: r.status, headers: { "Content-Type": "application/json" } });
};
"""

# the page script: open Slicer presets and read the bad-colour notes and the whole status group
DRIVE = """
location.hash = "#presets";
await until(() => [...document.querySelectorAll("main .kv__key")].length, "the preset build status");
await sleep(300);
const bad = [...document.querySelectorAll("main .result[data-state=bad]")].map(text);
const when = (at) => new Date(at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
return { bad, time: when("2026-12-13T07:05:00Z") };
"""


def _run(url, tmp_path, failure: str) -> dict:
    return _drive(url, tmp_path, DRIVE, 1280, "light", init_js=ARM.replace("__FAILURE__", failure))


@pytest.mark.parametrize("served_web", ["all-covered"], indirect=True)
def test_a_pc_failure_is_shown_with_its_time(served_web, tmp_path):
    out = _run(served_web.url, tmp_path, '{"class": "error_crash", "text": "see its log on the PC", "at": "2026-12-13T07:05:00Z"}')
    assert T("presets_pc_failure_at", time=out["time"], text="see its log on the PC") in out["bad"], out


@pytest.mark.parametrize("served_web", ["all-covered"], indirect=True)
def test_the_hubs_own_flag_is_shown_without_a_time(served_web, tmp_path):
    out = _run(served_web.url, tmp_path, '{"class": "empty_build", "text": "the current build has no presets", "at": null}')
    assert T("presets_pc_failure", text="the current build has no presets") in out["bad"], out


@pytest.mark.parametrize("served_web", ["all-covered"], indirect=True)
def test_no_failure_shows_no_failure_line(served_web, tmp_path):
    out = _run(served_web.url, tmp_path, '"none"')
    assert not [b for b in out["bad"] if "Slicer Sync" in b], out


@pytest.mark.parametrize("served_web", ["all-covered"], indirect=True)
def test_a_failure_whose_text_is_only_whitespace_shows_no_failure_line(served_web, tmp_path):
    out = _run(served_web.url, tmp_path, '{"class": "error_crash", "text": " \\t\\n ", "at": "2026-12-13T07:05:00Z"}')
    assert not [b for b in out["bad"] if "Slicer Sync" in b], out
