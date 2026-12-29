"""Every navigation label, measured line by line in a browser: each language, look and width, with the text at 100 and 200 percent.

A label that fits on one line stays on one line. A longer one breaks at a space or a hyphen first, and inside a word only where
the word is wider than its place, with a hyphen shown. No label is cut off. The rail has its token width at 100 percent and grows with
the text, so this holds at 200 percent too."""
import io
import json
import subprocess
from pathlib import Path

import pytest

from spoolwarden import languages
import test_web_app_audit
from test_hub_page_audit import hub_app, _node, _missing  # noqa: F401  (hub_app is a fixture)
from test_hub_presets_ui import hub  # noqa: F401  (a fixture)
from test_web_app_audit import PrintersKit, served_printers  # noqa: F401  (served_printers is a fixture)

DRIVER = Path(__file__).resolve().parents[2] / "tests" / "hub_drive.mjs"  # the page driver of the Hub tests
LANGUAGES = ["en", "de", "ru"]  # the languages the product ships
LOOKS = ["console", "workbench", "palette", "panes"]  # every look of the pages
WIDTHS = [601, 700, 1024, 1280]  # both sides of each layout change above the phone width
SIZES = [100, 150, 200]  # text size in percent of the browser's default
RAIL = {"console": 76, "workbench": 88}  # the rail's token width in px, of the looks that have a rail

# Browser driver steps: load the page in one language, then log one row per label for every look, width and text size
STEPS = r"""
const measure = () => {
  const nav = document.querySelector(".shell > .nav"), navBox = nav.getBoundingClientRect(), navStyle = getComputedStyle(nav);
  const navLeft = navBox.left + nav.clientLeft, navRight = navLeft + nav.clientWidth;
  const navRoom = nav.clientWidth - parseFloat(navStyle.paddingLeft) - parseFloat(navStyle.paddingRight);
  const round = (n) => Math.round(n * 100) / 100;
  return [...nav.querySelectorAll(".nav__group a.nav__item")].filter((a) => a.getClientRects().length).map((item) => {
    const label = item.querySelector(".nav__label"), box = item.getBoundingClientRect(), style = getComputedStyle(item), place = label.getBoundingClientRect();
    const chars = [], walker = document.createTreeWalker(label, NodeFilter.SHOW_TEXT);
    for (let node; (node = walker.nextNode());) {
      if (node.parentElement.closest(".sr, .nav__label-short")) continue;
      for (let i = 0; i < node.length; i++) {
        const range = document.createRange();
        range.setStart(node, i); range.setEnd(node, i + 1);
        chars.push({ char: node.data[i], node, rect: [...range.getClientRects()].find((r) => r.width > 0) });
      }
    }
    // the width on one line, in the label's own font
    const natural = (text) => {
      const probe = document.createElement("span");
      probe.style.cssText = "position:absolute;visibility:hidden;white-space:nowrap;max-width:none";
      probe.textContent = text; label.append(probe);
      const width = probe.getBoundingClientRect().width; probe.remove();
      return width;
    };
    const ring = getComputedStyle(label, "::after"), extra = ring.content === "none" || ring.display === "none" ? 0 : parseFloat(ring.width) + 2 * parseFloat(ring.borderLeftWidth) + parseFloat(ring.marginLeft);
    let left = navLeft, right = navRight, room = nav.clientWidth;
    if (style.display === "grid") { left = place.left; right = place.right; room = place.width - extra; }
    else if (style.flexDirection === "row") {
      right = Math.min(navRight, box.right - parseFloat(style.paddingRight));
      room = document.documentElement.dataset.look === "palette" ? navRoom - (box.width - place.width) : right - place.left;
      room -= extra;
    }
    // a hyphen drawn at a break: the element between the two letters, which has a width only there
    const hyphens = [...label.querySelectorAll(".nav__break")].filter((e) => e.getBoundingClientRect().width > 0);
    const hyphenBetween = (a, b) => hyphens.find((e) => a.node.compareDocumentPosition(e) & 4 && e.compareDocumentPosition(b.node) & 4);
    const text = chars.map((c) => c.char).join(""), breaks = [], words = [];
    let lines = 1, last = null;
    for (const [i, c] of chars.entries()) {
      if (!c.rect || !c.char.trim()) continue;
      if (last !== null && c.rect.top > chars[last].rect.top + c.rect.height / 2) {
        lines++;
        if (last === i - 1 && chars[last].char !== "-") breaks.push({ at: i, hyphen: !!hyphenBetween(chars[last], c) });
      }
      last = i;
    }
    for (const m of text.matchAll(/[^\s-]+-?/g)) {
      const inside = breaks.filter((b) => b.at > m.index && b.at < m.index + m[0].length);
      const box = chars[m.index].node.parentElement.closest("[data-part], .nav__word");
      const parts = box ? [...box.childNodes].filter((n) => n.nodeType === 3).map((n) => n.data) : [m[0]];
      const part = Math.max(...parts.map((text, i) => natural(text + (i < parts.length - 1 ? "-" : ""))));
      words.push({ word: m[0], width: round(natural(m[0])), part: round(part), breaks: inside.length, bare: inside.filter((b) => !b.hyphen).length });
    }
    const drawn = [...chars.filter((c) => c.rect && c.char.trim()).map((c) => c.rect), ...hyphens.map((e) => e.getBoundingClientRect())];
    const over = Math.max(...drawn.map((r) => Math.max(left - r.left, r.right - right, box.top - r.top, r.bottom - box.bottom)));
    return { id: item.hash, text, lines, width: round(natural(text)), room: round(room), over: round(over), words, rail: nav.offsetWidth, inner: nav.clientWidth, height: round(box.height) };
  });
};
export default async function run(page) {
  const { lang, looks, widths, sizes } = JSON.parse(page.arg), sleep = (ms) => new Promise((ok) => setTimeout(ok, ms));
  const ready = "window.__old !== true && document.querySelectorAll('.shell > .nav .nav__item').length > 3";
  await page.waitFor(ready, "the navigation");
  if (lang !== "en") {
    await page.eval(`window.__old = true; document.cookie = "spoolwarden_lang=${lang}; path=/"; setTimeout(() => location.reload(), 0); true`);
    await sleep(300);
    await page.waitFor(ready, "the navigation in " + lang);
  }
  await page.eval("document.fonts.ready.then(() => true)");
  await page.settled();
  for (const look of looks) for (const width of widths) for (const size of sizes) {
    await page.send("Emulation.setDeviceMetricsOverride", { width, height: 800, deviceScaleFactor: 1, mobile: false });
    await page.eval(`SW.setLook("${look}"); document.documentElement.style.fontSize = "${size}%"; new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(() => ok(true))))`);
    // the width of the rail's colour behind a page taller than the window (only the Hub paints it)
    const painted = await page.eval(`(() => {
      const shell = document.querySelector(".shell"), { backgroundImage, backgroundSize } = getComputedStyle(shell);
      if (backgroundImage === "none") return null;
      const probe = document.createElement("div");
      probe.style.cssText = "position:fixed;width:" + backgroundSize.slice(0, backgroundSize.lastIndexOf(" "));
      shell.append(probe);
      const width = probe.getBoundingClientRect().width;
      probe.remove();
      return width;
    })()`);
    page.log({ look, width, size, painted, settings: await page.eval("SW.t('nav_settings')"), labels: await page.eval(`(${measure})()`) });
  }
}
"""


class LanguageKit(PrintersKit):
    """The web app's fake kit with every language pack installed."""

    def get(self, path):
        if path == "/api/languages":
            return {"hub": "en", "languages": [{"code": code, "name": code, "installed": True} for code in LANGUAGES[1:]]}
        return super().get(path)

    def raw(self, path):
        if path.startswith("/api/strings/"):
            return 200, "text/javascript", io.BytesIO(languages.strings_js(path.split("/")[-1].removesuffix(".js")))
        return super().raw(path)


@pytest.fixture
def web(monkeypatch, request):
    monkeypatch.setattr(test_web_app_audit, "PrintersKit", LanguageKit)
    return request.getfixturevalue("served_printers")


def problems(row):
    """What is wrong with one measured label, in words."""
    out = []
    if row["width"] <= row["room"] and row["lines"] > 1:
        out.append("fits on one line but has more")
    if any(w["width"] <= row["room"] and w["breaks"] for w in row["words"]):
        out.append("a word that fits is broken")
    if any(w["bare"] for w in row["words"]):
        out.append("a word is broken without a hyphen")
    if row["over"] > 1:
        out.append("cut off")
    return out


def drive(url, script, arg, tmp_path):
    """Run driver steps on the page at `url` and return what they logged."""
    node = _node()
    if not node:
        _missing("Node 22 required")
    driver, steps = tmp_path / "labels.mjs", tmp_path / "steps.mjs"
    source = DRIVER.read_text(encoding="utf-8").replace('from "./', 'from "' + DRIVER.parent.as_uri() + "/")
    driver.write_text(source.replace("const api = {", "const api = { send,"), encoding="utf-8")
    steps.write_text(script, encoding="utf-8")
    run = subprocess.run([node, str(driver), "--url", url, "--steps", str(steps), "--width", "1280", "--arg", json.dumps(arg)],
                         capture_output=True, encoding="utf-8", timeout=300)
    if run.returncode == 3:
        _missing("Chrome, Chromium or Edge required")
    assert run.returncode == 0, run.stdout[-1500:] + run.stderr[-600:]
    return json.loads(run.stdout)["log"]


def check_labels(app, url, lang, tmp_path):
    views = drive(url, STEPS, {"lang": lang, "looks": LOOKS, "widths": WIDTHS, "sizes": SIZES}, tmp_path)
    texts = json.loads((DRIVER.parents[1] / "strings" / f"{lang}.json").read_text(encoding="utf-8"))
    assert len(views) == len(LOOKS) * len(WIDTHS) * len(SIZES)
    wrong = []
    for view in views:
        print("LABELS", app, lang, json.dumps(view, ensure_ascii=False), flush=True)
        assert view["settings"] == texts["nav_settings"] and len(view["labels"]) > 3, view      # the page speaks this language
        wrong += [(view["look"], view["width"], view["size"], row["text"], why) for row in view["labels"] for why in problems(row)]
        if view["look"] in RAIL and (view["look"] == "console" or view["width"] < 1025 or app == "Web"):
            rail, token = view["labels"][0]["rail"], RAIL[view["look"]]
            want = min(token + 4.75 * 16 * view["size"] / 100 - 76, view["width"] / 4) if view["size"] > 100 else token      # the rail grows with the text, up to a quarter of the window
            assert abs(rail - want) <= 1, (view["look"], view["width"], view["size"], rail, want)
            assert app == "Web" or abs(view["painted"] - want) <= 1, (view["look"], view["width"], view["size"], view["painted"], want)
        if view["look"] not in RAIL:      # a look without a rail paints no strip behind the page, at any text size
            assert not view["painted"], (view["look"], view["width"], view["size"], view["painted"])
    assert not wrong, f"{len(wrong)} of {sum(len(v['labels']) for v in views)} labels: {wrong}"


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang", LANGUAGES)
def test_hub_labels(hub, lang, tmp_path):  # noqa: F811
    check_labels("Hub", hub, lang, tmp_path)


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang", LANGUAGES)
def test_web_labels(web, lang, tmp_path):
    check_labels("Web", web, lang, tmp_path)


# Browser driver steps: in German, the accessible name of the hyphenated label and Find in page for it, in every look and width
NAME_STEPS = r"""
export default async function run(page) {
  const { looks, widths, word, id } = JSON.parse(page.arg), sleep = (ms) => new Promise((ok) => setTimeout(ok, ms));
  const ready = "window.__old !== true && document.querySelectorAll('.shell > .nav .nav__item').length > 3";
  await page.waitFor(ready, "the navigation");
  await page.eval(`window.__old = true; document.cookie = "spoolwarden_lang=de; path=/"; setTimeout(() => location.reload(), 0); true`);
  await sleep(300);
  await page.waitFor(ready, "the navigation in German");
  await page.settled();
  for (const look of looks) for (const width of widths) {
    await page.send("Emulation.setDeviceMetricsOverride", { width, height: 800, deviceScaleFactor: 1, mobile: false });
    await page.eval(`SW.setLook("${look}"); new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(() => ok(true))))`);
    const { root } = await page.send("DOM.getDocument");
    const { nodeId } = await page.send("DOM.querySelector", { nodeId: root.nodeId, selector: `.shell > .nav .nav__group .nav__item[href="${id}"]` });
    const { nodes } = await page.send("Accessibility.getPartialAXTree", { nodeId, fetchRelatives: false });
    const found = await page.eval(`(() => {
      getSelection().removeAllRanges();
      for (let i = 0; i < 20 && window.find(${JSON.stringify(word)}, true); i++) {
        const at = getSelection().anchorNode;
        if ((at.nodeType === 1 ? at : at.parentElement).closest(".shell > .nav")) return true;
      }
      return false;
    })()`);
    page.log({ look, width, name: nodes[0].name.value, found });
  }
}
"""


@pytest.mark.browser_audit
def test_a_hyphenated_label_is_read_and_found_as_one_word(hub, tmp_path):  # noqa: F811
    word = json.loads((DRIVER.parents[1] / "strings" / "de.json").read_text(encoding="utf-8"))["nav_slicer_presets"]
    assert "-" in word and " " not in word, word
    views = drive(hub, NAME_STEPS, {"looks": LOOKS, "widths": WIDTHS, "word": word, "id": "#presets"}, tmp_path)
    print("NAMES", json.dumps(views, ensure_ascii=False), flush=True)
    assert len(views) == len(LOOKS) * len(WIDTHS)
    wrong = [view for view in views if not view["name"].startswith(word) or not view["found"]]
    assert not wrong, wrong


# Browser driver steps: in every look, window width and text size, open each section and log how far the page is wider than the window
SIDEWAYS_STEPS = r"""
export default async function run(page) {
  const { lang, looks, widths, sizes } = JSON.parse(page.arg), sleep = (ms) => new Promise((ok) => setTimeout(ok, ms));
  const ready = "window.__old !== true && document.querySelectorAll('.shell > .nav .nav__item').length > 3";
  await page.waitFor(ready, "the navigation");
  if (lang !== "en") {
    await page.eval(`window.__old = true; document.cookie = "spoolwarden_lang=${lang}; path=/"; setTimeout(() => location.reload(), 0); true`);
    await sleep(300);
    await page.waitFor(ready, "the navigation in " + lang);
  }
  await page.settled();
  const sections = await page.eval(`[...new Set([...document.querySelectorAll(".shell > .nav .nav__group a.nav__item")].map((a) => a.hash))]`);
  for (const look of looks) for (const width of widths) for (const size of sizes) {
    await page.send("Emulation.setDeviceMetricsOverride", { width, height: 800, deviceScaleFactor: 1, mobile: false });
    await page.eval(`SW.setLook("${look}"); document.documentElement.style.fontSize = "${size}%"; true`);
    for (const section of sections) {
      const wider = await page.eval(`(async () => {
        location.hash = ${JSON.stringify(section)};
        await new Promise((ok) => setTimeout(ok, 150));
        await new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(ok)));
        const root = document.documentElement;
        return Math.max(root.scrollWidth, document.body.scrollWidth) - root.clientWidth;
      })()`);
      page.log({ look, width, size, section, wider });
    }
  }
}
"""
SIDEWAYS_WIDTHS = [320, 375, 601, 768, 1024, 1280]  # from the narrowest phone to a wide window, both sides of each layout change
SIDEWAYS_SIZES = [100, 150, 200]  # text size in percent of the browser's default


def check_sideways(url, lang, tmp_path):
    views = drive(url, SIDEWAYS_STEPS, {"lang": lang, "looks": LOOKS, "widths": SIDEWAYS_WIDTHS, "sizes": SIDEWAYS_SIZES}, tmp_path)
    assert len(views) >= len(LOOKS) * len(SIDEWAYS_WIDTHS) * len(SIDEWAYS_SIZES) * 3, len(views)
    wide = [(v["look"], v["width"], v["size"], v["section"], v["wider"]) for v in views if v["wider"] > 0]
    worst = {}  # (look, width, size) -> the widest overshoot in px and the sections that show it
    for look, width, size, section, wider in wide:
        top, names = worst.get((look, width, size), (0, []))
        worst[(look, width, size)] = (max(top, wider), names + [section])
    assert not wide, f"{len(wide)} of {len(views)} views scroll sideways: {worst}"


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang", ["en", "de"])
def test_hub_pages_do_not_scroll_sideways(hub, lang, tmp_path):  # noqa: F811
    check_sideways(hub, lang, tmp_path)


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang", ["en", "de"])
def test_web_pages_do_not_scroll_sideways(web, lang, tmp_path):
    check_sideways(web, lang, tmp_path)


# Browser driver steps: change the look and the window width in turn and log every error the page reports
OBSERVER_STEPS = r"""
export default async function run(page) {
  const { looks, widths } = JSON.parse(page.arg);
  await page.waitFor("document.querySelectorAll('.shell > .nav .nav__item').length > 3", "the navigation");
  await page.eval(`window.__errors = []; addEventListener("error", (e) => window.__errors.push(String(e.message))); true`);
  for (const look of looks) for (const width of widths) {
    await page.send("Emulation.setDeviceMetricsOverride", { width, height: 800, deviceScaleFactor: 1, mobile: false });
    await page.eval(`SW.setLook("${look}"); new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(() => ok(true), 100))))`);
  }
  page.log({ errors: await page.eval("window.__errors") });
}
"""


@pytest.mark.browser_audit
def test_changing_the_look_raises_no_resize_observer_notice(hub, tmp_path):  # noqa: F811
    log = drive(hub, OBSERVER_STEPS, {"looks": LOOKS * 2, "widths": [601, 1024]}, tmp_path)
    assert log == [{"errors": []}], log


# Browser driver steps: in every look, tablet width and text size, scroll a long page and log how far the top bar (or the
# Palette pills) covers the navigation and the Settings chips, and the height left for content
COVERED_STEPS = r"""
export default async function run(page) {
  const { looks, widths, sizes, hash } = JSON.parse(page.arg);
  await page.waitFor("document.querySelectorAll('.shell > .nav .nav__item').length > 3", "the navigation");
  if (hash) await page.eval(`location.hash = "${hash}"; true`);
  await page.settled();
  for (const look of looks) for (const width of widths) for (const size of sizes) {
    await page.send("Emulation.setDeviceMetricsOverride", { width, height: 800, deviceScaleFactor: 1, mobile: false });
    await page.eval(`SW.setLook("${look}"); document.documentElement.style.fontSize = "${size}%"; true`);
    const seen = await page.eval(`(async () => {
      const frame = () => new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(ok)));
      (document.querySelector(".settings") || document.querySelector(".shell__main")).style.minHeight = "4000px";
      scrollTo(0, 0);
      await new Promise((ok) => setTimeout(ok, 200));
      scrollTo(0, 900);
      await frame();
      const stuck = (el) => !!el && getComputedStyle(el).position === "sticky";
      const topbar = document.querySelector(".topbar"), nav = document.querySelector(".shell > .nav");
      const chips = document.querySelector(".settings .subnav"), bar = topbar.getBoundingClientRect(), box = nav.getBoundingClientRect();
      const pills = document.documentElement.dataset.look === "palette" && stuck(nav);
      const above = Math.max(0, stuck(topbar) ? bar.bottom : 0, pills ? box.bottom : 0);
      const shown = !!chips && chips.getClientRects().length > 0 && chips.getBoundingClientRect().height > 0;
      const list = shown && stuck(chips) ? chips.getBoundingClientRect() : null;
      return { wrapped: document.querySelector(".shell").hasAttribute("data-bar"), shown, scrolled: scrollY, bar: bar.height, barStuck: stuck(topbar),
        covered: bar.bottom - box.top, chips: !!chips, chipsCovered: list ? above - list.top : 0,
        room: innerHeight - Math.max(above, list ? list.bottom : 0) };
    })()`);
    page.log({ look, width, size, ...seen });
  }
}
"""
# Browser driver steps: open a printer's detail in the Panes look on a wide window with large text, at the top of the page,
# and log how far the top bar covers the pane
PANE_STEPS = r"""
export default async function run(page) {
  await page.waitFor("document.querySelectorAll('.shell > .nav .nav__item').length > 3", "the navigation");
  await page.eval(`location.hash = "#printers"; true`);
  await page.waitFor("document.querySelector('.coll--printers .coll__expand')", "the printers list");
  for (const width of [1025, 1280]) for (const size of [100, 150, 200]) {
    await page.send("Emulation.setDeviceMetricsOverride", { width, height: 800, deviceScaleFactor: 1, mobile: false });
    await page.eval(`SW.setLook("panes"); document.documentElement.style.fontSize = "${size}%"; scrollTo(0, 0); true`);
    await page.eval(`(() => { const b = document.querySelector(".coll--printers .coll__expand");
      if (b.getAttribute("aria-expanded") !== "true") b.click(); return true; })()`);
    const seen = await page.eval(`(async () => {
      await new Promise((ok) => setTimeout(ok, 300));
      const pane = document.querySelector(".coll--printers .coll__row--detail:not([hidden])").getBoundingClientRect();
      return { covered: document.querySelector(".topbar").getBoundingClientRect().bottom - pane.top };
    })()`);
    page.log({ width, size, ...seen });
  }
}
"""


@pytest.mark.browser_audit
def test_hub_top_bar_leaves_the_detail_pane_in_view(hub, tmp_path):  # noqa: F811
    views = drive(hub, PANE_STEPS, {}, tmp_path)
    assert len(views) == 6 and all(v["covered"] <= 1.5 for v in views), views


COVERED_WIDTHS = [601, 700, 768, 1024]  # tablet widths, where the top bar can wrap
COVERED_SIZES = [100, 150, 200]  # text size in percent of the browser's default
COVERED_ROOM = 300  # px of the 800 px window that a one-row bar and what sticks with it must leave for content


def check_covered(url, tmp_path, hash=""):
    arg = {"looks": LOOKS, "widths": COVERED_WIDTHS, "sizes": COVERED_SIZES, "hash": hash}
    views = drive(url, COVERED_STEPS, arg, tmp_path)
    assert len(views) == len(LOOKS) * len(COVERED_WIDTHS) * len(COVERED_SIZES), len(views)

    def wrong(rule):
        return [(v["look"], v["width"], v["size"], v) for v in views if not rule(v)][:8]

    assert not wrong(lambda v: v["scrolled"] > 100)
    assert not wrong(lambda v: v["size"] > 100 or not v["wrapped"])    # one row at 100 percent text
    assert not wrong(lambda v: v["barStuck"] != v["wrapped"])          # the bar sticks only while it has one row
    assert not wrong(lambda v: v["covered"] <= 0.5 and v["chipsCovered"] <= 0.5)
    assert not wrong(lambda v: v["room"] >= (799 if v["wrapped"] and not v["shown"] else COVERED_ROOM))
    assert not hash or all(v["chips"] for v in views)


@pytest.mark.browser_audit
@pytest.mark.parametrize("hash", ["", "#settings"])
def test_hub_top_bar_covers_no_navigation(hub, tmp_path, hash):  # noqa: F811
    check_covered(hub, tmp_path, hash)


@pytest.mark.browser_audit
def test_web_top_bar_covers_no_navigation(web, tmp_path):
    check_covered(web, tmp_path)


# page steps that measure the printer page's head at one width and language
PRINTER_HEAD_STEPS = r"""
export default async function run(page) {
  const { lang, looks, width } = JSON.parse(page.arg), sleep = (ms) => new Promise((ok) => setTimeout(ok, ms));
  const ready = "window.__old !== true && document.querySelectorAll('.shell > .nav .nav__item').length > 3";
  await page.waitFor(ready, "the navigation");
  if (lang !== "en") {
    await page.eval(`window.__old = true; document.cookie = "spoolwarden_lang=${lang}; path=/"; setTimeout(() => location.reload(), 0); true`);
    await sleep(300);
    await page.waitFor(ready, "the navigation in " + lang);
  }
  await page.send("Emulation.setDeviceMetricsOverride", { width, height: 800, deviceScaleFactor: 1, mobile: false });
  await page.eval(`location.hash = "#printers"; true`);
  await page.waitFor("!!document.querySelector('.coll--printers .coll__head')", "the printers table");
  for (const look of looks) {
    await page.eval(`SW.setLook("${look}"); document.fonts.ready.then(() => new Promise((ok) => requestAnimationFrame(() => requestAnimationFrame(() => ok(true)))))`);
    page.log({ look, broken: await page.eval(`(() => {
      const out = [];
      for (const cell of document.querySelectorAll(".coll--printers .coll__head .coll__cell")) {
        if (cell.getBoundingClientRect().width < 8) continue;      // hidden from sight: the stacked layout's headers
        const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
        for (let node; (node = walker.nextNode());) {
          if (node.parentElement.closest(".sr")) continue;
          for (const word of node.data.matchAll(/[^\\s-]+/g)) {
            const range = document.createRange();
            range.setStart(node, word.index); range.setEnd(node, word.index + word[0].length);
            const box = cell.getBoundingClientRect(), rects = [...range.getClientRects()].filter((r) => r.width > 0);
            if (new Set(rects.map((r) => Math.round(r.top))).size > 1 || rects.some((r) => r.right > box.right + 1)) out.push(word[0]);
          }
        }
      }
      return out;
    })()`) });
  }
}
"""


@pytest.mark.browser_audit
@pytest.mark.parametrize("lang", LANGUAGES)
def test_hub_printers_table_header_breaks_no_word(hub, lang, tmp_path):  # noqa: F811
    views = drive(hub, PRINTER_HEAD_STEPS, {"lang": lang, "looks": LOOKS, "width": 1400}, tmp_path)
    assert len(views) == len(LOOKS)
    assert not [v for v in views if v["broken"]], views
