"""The Slicer presets section of the Hub page (the design, Hub page), pressed in a real headless browser through
tests/page_drive.mjs: each control reaches the same Hub route as before (the Hub's own functions are watched, in order), and
the page says what the catalogue says. The page is served with the data of test_hub_page_audit.py (a first install and a
rebuild with an update waiting). The same skip rules as the page audit: no Node 22 or no browser is a skip (a failure with
AUT5_REQUIRED=1)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from spoolwarden import cli, profiles_api
from spoolwarden.cli import cmd_catalog_presets
from spoolwarden.profiles import builds
from spoolwarden.profiles import lines as lines_mod
from spoolwarden.setup_console import presets_tab

from test_hub_page_audit import _missing, _node, _serve, hub_app  # noqa: F401
from test_setup_page import CODE

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "tests" / "page_drive.mjs"
SCRIPT = ROOT / "tests" / "hub_presets_drive.js"
TEXTS = json.loads((ROOT / "strings" / "en.json").read_text(encoding="utf-8"))


class AsHttps:
    """ASGI wrapper for a test server that has no certificate: the Hub's changes accept only an Origin of https://<host>
    (setup_page._origin_ok), so the browser's http origin is sent on as that (the shipped code is untouched)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            host = dict(scope["headers"]).get(b"host", b"")
            scope["headers"] = [(k, b"https://" + host if k == b"origin" else v) for k, v in scope["headers"]]
        await self.app(scope, receive, send)


@pytest.fixture
def hub(hub_app):  # noqa: F811
    running = _serve(AsHttps(hub_app[0]), hub_app[1])
    try:
        yield running.url + "/setup"
    finally:
        running.stop()


def T(key: str, **v) -> str:
    """A catalogue text with its variables filled in (the plural form by `count`, as SW.t)."""
    text = TEXTS[key]
    if isinstance(text, dict):
        text = text["one" if v.get("count") == 1 else "other"]
    for name, value in v.items():
        text = text.replace("{" + name + "}", str(value))
    return text


def _drive(url: str, tmp_path: Path, script: str | None = None, width: int = 1280) -> dict:
    node = _node()
    if not node:
        _missing("the page driver needs Node 22 or later")
    file = tmp_path / "drive.js"
    file.write_text((script or SCRIPT.read_text(encoding="utf-8")).replace("__CODE__", CODE), encoding="utf-8")
    run = subprocess.run([node, str(DRIVER), "--url", url, "--script", str(file), "--width", str(width)], capture_output=True, encoding="utf-8", timeout=300)
    if run.returncode == 2 and "no Chrome, Edge or Chromium" in run.stderr:
        _missing("the page driver needs a Chrome, Edge or Chromium (set AUT5_BROWSER)")
    if run.returncode == 3:
        _missing("page driver: " + run.stderr.strip().replace("AUT-5: ", "", 1))
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout)


CHOSEN = [{"line_id": "l1", "target": "bambu", "name": "Generic PLA @BBL X1C", "file": "p.json", "keys": list("abcdefg")},
          {"line_id": "l2", "target": "orca", "name": "Polymaker PLA", "file": None, "keys": ["x"]}]


def test_every_control_of_the_section_reaches_its_hub_route(hub, monkeypatch, tmp_path):
    seen: list = []
    real_parent, real_status = cli.set_parent_checked, profiles_api._status_view
    refused = []

    def status_view():
        """The Hub's status with Slicer Sync reported in and two updates waiting (the section reads this)."""
        return {**real_status(), "pc": {"last_upload": None}, "orca_presets": 3, "updates": {"count": 2, "lines": 2, "accepted": 0, "yours": 1}}

    def apply_updates(line_id=None, all_=False, dry_run=True, only=None, expect_stamp=None):
        if dry_run:
            seen.append(("dry run", line_id, all_))
            return {"stamp": "s1", "chosen": CHOSEN}
        if not refused:
            refused.append(1)                                        # a build came after the first list: the 409, once
            seen.append(("accept refused", sorted(only), expect_stamp))
            raise builds.UpdatesChanged()
        seen.append(("accept", line_id, all_, sorted(only), expect_stamp))
        return {"stamp": "s1", "chosen": CHOSEN}

    def set_parent_checked(line_id, parent, orca=False):
        seen.append(("set parent", line_id, parent, orca))
        if orca:                                                     # the Orca library is not in this fixture
            return type("Saved", (), {"orca_parent": parent, "bambu_parent": None})()
        return real_parent(line_id, parent, orca=orca)

    def parents(material, target):
        seen.append(("parents", target))
        return {"parents": ["Orca Basic", "Generic PLA"] if target == "orca" else ["Bambu PLA Basic", "Generic PLA"], "synced": True}

    monkeypatch.setattr(builds, "request_rebuild", lambda reason: seen.append(("build", reason)))
    monkeypatch.setattr(builds, "restore_deleted_next", lambda: seen.append(("restore flag",)))
    monkeypatch.setattr(builds, "apply_updates", apply_updates)
    monkeypatch.setattr(cmd_catalog_presets, "set_parent_checked", set_parent_checked)
    monkeypatch.setattr(cli, "set_parent_checked", set_parent_checked)
    monkeypatch.setattr(profiles_api, "_status_view", status_view)
    monkeypatch.setattr(presets_tab, "_parents", parents)

    page = _drive(hub, tmp_path)

    names = sorted(c["name"] for c in CHOSEN)
    assert seen[:7] == [("build", "asked for on the Hub page"),                       # Build now
                        ("restore flag",), ("build", "restore Slicer presets deleted in Bambu Studio"),   # Bring back deleted presets
                        ("dry run", None, True),                                         # Show what would change
                        ("accept refused", names, "s1"),                                 # Accept these: out of date, once
                        ("dry run", None, True),
                        ("accept", None, True, names, "s1")], seen                      # what the list showed, and its build
    # one request per press: Build now and Accept these were pressed twice each. Set parent: Bambu Studio saves; Orca Slicer
    # asks, is cancelled (nothing sent), asks again and saves
    assert [x[0] for x in seen[7:]] == ["parents", "set parent", "build", "parents", "parents", "set parent"], seen
    assert seen[8] == ("set parent", page["lineId"], "Generic PLA", False) and seen[-1] == ("set parent", page["lineId"], "Orca Basic", True), seen
    line = lines_mod.load()[page["lineId"]]
    assert page["lineName"] == T("presets_line_title", vendor=line.vendor, line=line.product) and "filament-kit" not in page["lineName"]
    assert page["setParentName"] == T("presets_set_parent_for", name=page["lineName"])
    assert page["dialogTitle"] == T("presets_parent_title", line=page["lineName"])
    assert page["menu"] == page["menuOrca"] == [T("presets_target_bambu"), T("presets_target_orca")]
    assert page["orcaSub"] == T("presets_parent_subline", target=T("presets_target_orca"), material=line.material)
    assert page["orcaOptions"] == ["Orca Basic", "Generic PLA"] and page["orcaSaved"] == T("presets_parent_saved")

    # the section's own words, from the catalogue
    assert page["title"] == T("nav_slicer_presets")
    assert page["cards"] == [T("presets_build_title"), T("presets_updates_title"), T("presets_lines_title")]
    assert T("presets_build_now") in page["head"][1] and T("presets_meta_sync") in page["head"][0]
    assert page["slicerSync"] == f"{T('status_ok')} {T('presets_sync_ok')}"
    assert page["columns"][1:] == [T("common_field_line"), T("common_field_material"), T("presets_col_presets"),
                                   T("common_field_bambu_parent"), *([T("presets_col_orca_parent")] if len(page["columns"]) == 7 else []), T("common_actions")]
    assert page["build"] == T("presets_build_asked")
    assert page["restore"] == T("presets_restore_asked")
    assert page["shown"]["result"].startswith(T("presets_updates_would", count=2))
    assert page["shown"]["items"] == [
        T("presets_updates_line", target=T("presets_target_bambu"), name=CHOSEN[0]["name"], file="p.json", keys="a, b, c, d, e, f, …"),
        T("presets_updates_line_nofile", target=T("presets_target_orca"), name=CHOSEN[1]["name"], keys="x")]
    assert page["stale"] == T("presets_updates_stale") and page["staleAcceptLeft"] is False
    assert page["accepted"] == T("presets_updates_accepted_result", count=2)
    assert page["menu"][0] == T("presets_target_bambu")
    assert page["dialogLabel"] == T("presets_parent_label")
    assert page["options"] == ["Bambu PLA Basic", "Generic PLA"]
    assert page["parentSaved"] == T("presets_parent_saved")
    assert page["parentShown"].startswith(T("common_field_bambu_parent") + "Generic PLA")


WAIT = r"""const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(look, what) { for (let i = 0; i < 300; i++) { const v = look(); if (v) return v; await sleep(100); } throw new Error("waited for " + what); }
const $ = (s, root = document) => root.querySelector(s);
const text = (el) => (el ? el.textContent.trim().replace(/\s+/g, " ") : null);
location.hash = "#presets";
"""


def test_on_a_phone_the_parents_are_in_the_rows_expansion(hub, tmp_path):
    page = _drive(hub, tmp_path, WAIT + """
await until(() => $(".coll--lines .coll__item"), "the product lines");
const item = $(".coll--lines .coll__item"), expand = $(".coll__expand", item), detail = $(".detail", item);
const before = { hidden: detail.hidden, shown: !!detail.getClientRects().length, parentCells: [...item.querySelectorAll('[data-prio="3"]')].some((c) => c.getClientRects().length) };
expand.click();
await until(() => !detail.hidden, "the expansion");
return { before, expanded: expand.getAttribute("aria-expanded"), facts: [...detail.querySelectorAll(".kv__key")].filter((k) => k.getClientRects().length).map(text), shown: !!detail.getClientRects().length };
""", width=320)
    assert page["before"] == {"hidden": True, "shown": False, "parentCells": False}       # the parents are not in the row itself
    assert page["expanded"] == "true" and page["shown"] is True and page["facts"][0] == T("common_field_bambu_parent")


def test_switched_off_the_section_says_so_and_offers_features(hub_app, tmp_path):
    from spoolwarden import config
    cfg = config.load()
    cfg["modules"]["presets"] = False
    config.save(cfg)
    running = _serve(*hub_app)
    try:
        page = _drive(running.url + "/setup", tmp_path, WAIT + """
await until(() => $(".empty"), "the switched off state");
return { title: text($(".empty__title")), text: text($(".empty__text")), link: $(".empty a").getAttribute("href"),
  build: !!$('[data-action="build"]'), cards: document.querySelectorAll("main .card").length };
""")
    finally:
        running.stop()
    assert page == {"title": T("presets_off_title"), "text": T("presets_off_text"), "link": "#features", "build": False, "cards": 0}


def test_a_change_asks_for_the_code_first(hub, monkeypatch, tmp_path):
    seen: list = []
    monkeypatch.setattr(builds, "request_rebuild", lambda reason: seen.append(reason))
    page = _drive(hub, tmp_path, WAIT + """
await until(() => $('[data-action="build"]') && !$(".chip--lock .skeleton__line"), "the section and the lock");
const before = SW.lock.state;
$('[data-action="build"]').click();
const dlg = await until(() => $("dialog[open]"), "the unlock dialog");
const title = text($(".dialog__title", dlg));
const field = $("input", dlg);
field.value = "__CODE__";
$('[data-action="confirm"]', dlg).click();
const result = await until(() => text($('.result[data-state="ok"] .result__text')), "the result after the code");
return { before, title, result, after: SW.lock.state };
""")
    assert page == {"before": "locked", "title": T("unlock_title"), "result": T("presets_build_asked"), "after": "unlocked"}
    assert seen == ["asked for on the Hub page"]               # nothing was sent before the code


def test_the_header_of_a_section_left_before_its_read_returns_is_not_drawn(hub, monkeypatch, tmp_path):
    import time
    real = profiles_api._status_view

    def slow():
        time.sleep(2)
        return real()
    monkeypatch.setattr(profiles_api, "_status_view", slow)
    page = _drive(hub, tmp_path, WAIT + """
await until(() => $('main [aria-busy="true"]'), "the slow read to start");
location.hash = "#overview";
await sleep(3500);
return { hash: location.hash, build: !!$('[data-action="build"]'), meta: text($(".page-head__meta")), title: text($("h1")) };
""")
    # Overview draws its own meta line; what must not be there is the presets one
    assert {k: page[k] for k in ("hash", "build", "title")} == {"hash": "#overview", "build": False, "title": T("nav_overview")}, page
    assert "Last build" not in (page["meta"] or "") and T("presets_meta_sync") not in (page["meta"] or ""), page


def test_without_orca_slicer_presets_nothing_says_zero_for_orca(hub, monkeypatch, tmp_path):
    real = profiles_api._status_view
    monkeypatch.setattr(profiles_api, "_status_view", lambda: {**real(), "orca_presets": None})
    page = _drive(hub, tmp_path, WAIT + """
await until(() => $(".coll--lines .coll__item"), "the product lines");
return { head: text($(".page-head__meta")), build: text($("main .card p")), columns: document.querySelectorAll(".coll--lines .coll__head [role=columnheader]").length,
  hasMenu: $('[data-action="set-parent"]').getAttribute("aria-haspopup"),
  dialog: await (async () => { $('[data-action="set-parent"]').click(); const d = await until(() => $("dialog[open]"), "the parent dialog"); return text(d); })() };
""")
    assert "Orca" not in page["head"] and "Orca" not in page["build"], page
    assert page["columns"] == 6 and page["hasMenu"] is None and T("presets_target_bambu") in page["dialog"] and "Orca" not in page["dialog"], page


# the page script: the Build card's note of a wait for a silent sync PC, locked and then after the code
SILENT = WAIT + """
const note = () => document.body.innerText.split("\\n").find((l) => l.startsWith("Waiting for") && l.includes("has not synced since"));
await until(() => note() && !$(".chip--lock .skeleton__line"), "the wait");
const locked = { note: note(), named: document.body.innerText.split("\\n").some((l) => l.includes("has not synced since") && l.includes("Den PC")) };
$('[data-action="build"]').click();
const dlg = await until(() => $("dialog[open]"), "the unlock dialog");
$("input", dlg).value = "__CODE__";
$('[data-action="confirm"]', dlg).click();
await until(() => SW.lock.state === "unlocked" && !$("dialog[open]"), "the unlock");
location.hash = "#overview"; await sleep(500);
location.hash = "#presets";
await until(() => (note() || "").includes("Den PC"), "the named wait");
return { locked, note: note(), day: new Date("2026-11-02T12:00:00Z").toLocaleDateString() };
"""


def test_a_wait_for_a_silent_pc_names_it_and_the_day_on_the_page(hub, tmp_path, monkeypatch):
    monkeypatch.setattr(builds, "request_rebuild", lambda reason: None)
    monkeypatch.setattr(builds, "owner", lambda: "a")
    monkeypatch.setattr(builds.pairing, "device_name", lambda device_id: "Den PC")
    monkeypatch.setattr(builds, "_last_sync", lambda device_id, meta: 1_793_620_800.0)     # 2026-11-02 12:00 UTC
    builds._set_state(last_attempt={"at": 0, "ok": False, "error": builds.WAIT_LIVE})
    out = _drive(hub, tmp_path, SILENT)
    assert T("presets_wait_stale_unnamed", date=out["day"]) in out["locked"]["note"] and not out["locked"]["named"], out
    assert T("presets_wait_stale", pc="Den PC", date=out["day"]) in out["note"], out
