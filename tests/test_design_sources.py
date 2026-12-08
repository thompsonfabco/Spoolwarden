"""Design source tests of the design, platform mapping 3.4 ("Proposed tests"), one test function per check.

Test 2 here: tokens.json is complete and well-formed. Test 4: every token a component uses is a token. Test 6: the icon
sources, the sprite and the drawables. Later steps add the others to this file.
"""
import json
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from allowlist_files import text as allowlist_text

ROOT = Path(__file__).resolve().parent.parent
TOKENS = json.loads((ROOT / "tokens" / "tokens.json").read_text(encoding="utf-8"))
KNOWN_VERSIONS = (2,)

THEME_KEYS = {"label", "profile", "light", "dark", "type", "space", "radius", "size", "elevation", "motion", "derived",
              "extra"}
COLOURS = ["bg", "surface", "surface-2", "surface-3", "text", "muted", "border", "border-strong", "accent", "accent-hover",
           "on-accent", "accent-soft", "accent-text", "ok", "ok-soft", "warn", "warn-soft", "bad", "bad-soft", "on-bad",
           "info", "info-soft", "focus", "scrim", "code"]
TYPE = ["sans", "mono", "fs-xs", "fs-s", "fs-m", "fs-b", "fs-l", "fs-xl", "fs-2xl", "lh-body", "lh-title", "fw-text",
        "fw-label", "fw-title"]
SIZES = ["ctl", "ctl-phone", "top", "rail", "tab", "row", "gap", "drawer", "hairline", "nav-mark", "thumb", "qr", "side-w",
         "list-w", "content-max", "label-col", "thumb-s", "swatch-row-w", "swatch-row-h", "swatch-head", "empty-mark",
         "chip", "slot-label", "port-field", "column-max", "preview-max", "list-pane"]
MOTION = ["t-fast", "t", "t-slow", "ease"]
PROFILE = {"nav": {"rail", "sidebar", "pills", "list"}, "collection": {"table", "cards", "tiles", "rows"},
           "detail": {"inline", "card", "sheet", "pane"}}
ANDROID_FAMILIES = {"default", "monospace", "serif", "sans-serif"}

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
RGB_SLASH = re.compile(r"^rgb\((\d{1,3}) (\d{1,3}) (\d{1,3}) / (\.\d+|0|1|0\.\d+)\)$")
RGBA = re.compile(r"^rgba\((\d{1,3}),\s*(\d{1,3}),\s*(\d{1,3}),\s*(\.\d+|0|1|0\.\d+)\)$")
REM = re.compile(r"^(\d+(\.\d+)?)rem$")
PX = re.compile(r"^(\d+(\.\d+)?)px$")
MS = re.compile(r"^\d+ms$")
EASE = re.compile(r"^cubic-bezier\((-?[\d.]+),\s*(-?[\d.]+),\s*(-?[\d.]+),\s*(-?[\d.]+)\)$")
VAR = re.compile(r"var\(--([a-z0-9-]+)\)")

THEMES = list(TOKENS["themes"].items())
IDS = [name for name, _ in THEMES]


def _colour_ok(v):
    if HEX.match(v):
        return True
    m = RGB_SLASH.match(v) or RGBA.match(v)
    return bool(m) and all(0 <= int(m.group(i)) <= 255 for i in (1, 2, 3)) and 0 <= float(m.group(4)) <= 1


def test_version_is_known():
    assert TOKENS["version"] in KNOWN_VERSIONS


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_theme_has_every_group(name, t):
    assert set(t) == THEME_KEYS, sorted(set(t) ^ THEME_KEYS)
    assert isinstance(t["label"], str) and t["label"]
    assert isinstance(t["derived"], list) and all(isinstance(x, str) for x in t["derived"])   # notes, may be empty
    assert isinstance(t["extra"], dict)


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_colours_complete_and_parse(name, t):
    for mode in ("light", "dark"):
        assert list(t[mode]) == COLOURS or set(t[mode]) == set(COLOURS), (mode, sorted(set(t[mode]) ^ set(COLOURS)))
        bad = {k: v for k, v in t[mode].items() if not _colour_ok(v)}
        assert not bad, (mode, bad)


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_type(name, t):
    ty = t["type"]
    missing = [k for k in TYPE if k not in ty]
    assert not missing, missing
    for k in TYPE:
        if k.startswith("fs-"):
            m = REM.match(ty[k])
            assert m and float(m.group(1)) > 0, (k, ty[k])
        elif k.startswith(("lh-", "fw-")):
            float(ty[k])
        else:
            assert isinstance(ty[k], str) and ty[k], k
    assert set(ty.get("android", {})) == {"sans", "mono"}, ty.get("android")
    assert set(ty["android"].values()) <= ANDROID_FAMILIES, ty["android"]


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_space_strictly_increases(name, t):
    values = []
    for k, v in t["space"].items():
        m = PX.match(v)
        assert m and float(m.group(1)) > 0, (k, v)
        values.append(float(m.group(1)))
    assert values == sorted(values) and len(set(values)) == len(values), t["space"]


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_radius_lengths(name, t):
    for k, v in t["radius"].items():
        m = PX.match(v)
        assert m and float(m.group(1)) > 0, (k, v)


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_sizes_complete_and_positive(name, t):
    size = t["size"]
    missing = [k for k in SIZES if k not in size]
    assert not missing, missing
    for k, v in size.items():
        m = PX.match(v)
        assert m, (k, v)
        assert float(m.group(1)) > 0 or k == "rail", (k, v)
        if k.endswith("-phone"):
            assert k[: -len("-phone")] in size, k


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_elevation(name, t):
    el = t["elevation"]
    assert set(el) == {"light", "dark", "android"}, sorted(el)
    for mode in ("light", "dark"):
        assert set(el[mode]) == {"e0", "e2"}, (mode, el[mode])
        for k, v in el[mode].items():
            for ring in VAR.findall(v):
                assert ring in COLOURS, (mode, k, ring)          # a ring names a colour token
    assert set(el["android"]) == {"e0", "e2"}
    for k, v in el["android"].items():
        assert PX.match(v), (k, v)


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_motion(name, t):
    mo = t["motion"]
    assert set(mo) == set(MOTION), sorted(mo)
    for k in ("t-fast", "t", "t-slow"):
        assert MS.match(mo[k]), (k, mo[k])
    assert EASE.match(mo["ease"]), mo["ease"]


@pytest.mark.parametrize("name,t", THEMES, ids=IDS)
def test_profile_choices(name, t):
    assert set(t["profile"]) == set(PROFILE)
    for k, v in t["profile"].items():
        assert v in PROFILE[k], (k, v)

# ---- Test 4: every token a component uses is a token ----

SERVER = ROOT / "server" / "spoolwarden"
SHARED = ROOT / "web-shared"
KOTLIN_DIR = ROOT / "android" / "app" / "src" / "main" / "java"
ALLOWLIST = ROOT / "tests" / "allowlists" / "design_source"
BREAKPOINTS = {600, 601, 1024, 1025}
DEFAULT_LOOK = "console"

USED_VAR = re.compile(r"var\(\s*--([a-zA-Z0-9-]+)")
KOTLIN_USE = re.compile(r"\bSpoolwardenTheme\.(\w+)\.(\w+)")
MEDIA = re.compile(r"@media([^{]*)\{")
MEDIA_WIDTH = re.compile(r"width\s*(?::|[<>]=?)\s*([\d.]+)\s*([a-z]*)")
PROFILE_COMMENT = re.compile(r"/\*\s*profile:\s*([a-z-]+)=([a-z-]+)\s*\*/")
RULE_HEAD = re.compile(r"([^{}]+)\{")
DATA_LOOK = re.compile(r'^:root\[data-look="([a-z]+)"\]')

# Kotlin groups whose fields are styles, not tokens: only the group is checked
KOTLIN_STYLE_GROUPS = {"type": None}


def _camel(name):
    head, *rest = name.split("-")
    return head + "".join(p[:1].upper() + p[1:] for p in rest)


def _token_names():
    """Custom property names that are tokens: every group of every theme except `extra` and `derived`."""
    names = set()
    for t in TOKENS["themes"].values():
        for group in ("light", "dark", "type", "space", "radius", "size", "motion"):
            names.update(k for k in t[group] if k != "android")
        for mode in ("light", "dark"):
            names.update(t["elevation"][mode])
    return {n[: -len("-phone")] if n.endswith("-phone") else n for n in names}


# 02-components 1.4: "These three are the only script-set custom properties" (a swatch's colour, a level, a loading
# button's kept width). They are not tokens, and no other non-token name may appear.
SCRIPT_SET = {"swatch", "level", "btn-min"}
TOKEN_NAMES = _token_names() | SCRIPT_SET


def _kotlin_fields():
    sizes = {"control" if k == "ctl" else "controlPhone" if k == "ctl-phone" else _camel(k)
             for t in TOKENS["themes"].values() for k in t["size"]}
    return {
        "colors": {_camel(c) for c in COLOURS},
        "space": {f"s{i}" for i in range(1, 8)},
        "sizes": sizes,
        "density": {"control", "row", "gap"},
        "shapes": {"rS", "r", "rL"},
        "elevation": {"e0", "e2"},
        "motion": {"fast", "base", "slow", "easing"},
        **KOTLIN_STYLE_GROUPS,
    }


def _web_sources():
    files = [p for d in ("setup_static", "web/static") for p in sorted((SERVER / d).iterdir())
             if p.suffix in (".css", ".js") and "bundle" not in p.name]
    files += sorted(p for p in SHARED.iterdir() if p.suffix in (".css", ".js"))    # the shared components
    assert files
    return files


def _kotlin_sources():
    return [p for p in sorted(KOTLIN_DIR.rglob("*.kt")) if p.name != "SpoolwardenTokens.kt"]


def _allowlist():
    entries = {}
    for line in allowlist_text(ALLOWLIST).splitlines():
        if line.strip() and not line.startswith("#"):
            path, _, reason = (x.strip() for x in line.partition("|"))
            assert path and reason, f"allow-list line needs a file and a reason: {line!r}"
            entries[path] = reason
    return entries


def unknown_vars(text):
    return sorted({n for n in USED_VAR.findall(text) if n not in TOKEN_NAMES})


def bad_breakpoints(text):
    bad = []
    for prelude in MEDIA.findall(text):
        for value, unit in MEDIA_WIDTH.findall(prelude):
            if unit != "px" or float(value) not in BREAKPOINTS:
                bad.append(f"{value}{unit}")
    return bad


def unknown_kotlin(text):
    fields = _kotlin_fields()
    return sorted({f"{g}.{f}" for g, f in KOTLIN_USE.findall(text)
                   if g not in fields or (fields[g] is not None and f not in fields[g])})


def profile_group_errors(css):
    """Each `/* profile: key=choice */` group is keyed on exactly the themes whose profile has that choice."""
    errors = []
    marks = list(PROFILE_COMMENT.finditer(css))
    for i, m in enumerate(marks):
        key, choice = m.groups()
        end = marks[i + 1].start() if i + 1 < len(marks) else len(css)
        body = re.sub(r"/\*.*?\*/", "", css[m.end():end], flags=re.S)
        found = set()
        for head in RULE_HEAD.findall(body):
            for sel in head.split(","):
                sel = sel.strip()
                if sel and not sel.startswith("@"):
                    d = DATA_LOOK.match(sel)
                    found.add(d.group(1) if d else DEFAULT_LOOK)    # no qualifier: the default theme
        expected = {n for n, t in THEMES if t["profile"].get(key) == choice}
        if choice not in PROFILE.get(key, ()):
            errors.append(f"{key}={choice}: not a profile choice")
        elif found != expected:
            errors.append(f"{key}={choice}: keyed on {sorted(found)}, tokens.json says {sorted(expected)}")
    return errors


def test_allowlist_entries_are_needed():
    for path in _allowlist():
        f = ROOT / path
        assert f.is_file(), f"allow-listed file is gone, drop its line: {path}"
        assert unknown_vars(f.read_text(encoding="utf-8")), f"{path} uses only tokens now, drop its allow-list line"


def test_web_vars_are_tokens():
    allowed = _allowlist()
    for f in _web_sources():
        rel = f.relative_to(ROOT).as_posix()
        if rel not in allowed:
            assert not unknown_vars(f.read_text(encoding="utf-8")), (rel, "uses a name that is not a token")


def test_web_media_queries_use_the_edges():
    for f in _web_sources():
        assert not bad_breakpoints(f.read_text(encoding="utf-8")), f.name


def test_web_profile_groups():
    for f in _web_sources():
        if f.suffix == ".css":
            assert not profile_group_errors(f.read_text(encoding="utf-8")), f.name


def test_kotlin_theme_reads_are_tokens():
    for f in _kotlin_sources():
        assert not unknown_kotlin(f.read_text(encoding="utf-8")), f.name


def test_the_scan_sees_files():
    assert _web_sources() and _kotlin_sources()


def test_token_names_leave_out_extra():
    assert {"accent", "surface-2", "s1", "r-s", "ctl", "content-max", "e0", "fs-2xl", "ease"} <= TOKEN_NAMES
    assert not ({"accent-2", "lh-tight", "e1", "tap", "ctl-phone"} & TOKEN_NAMES)


def test_checks_fail_on_plants():
    assert unknown_vars("a { color: var(--not-a-token); b: var(--accent, red) }") == ["not-a-token"]
    assert unknown_vars("a { color: var(--accent-2) }") == ["accent-2"]                   # only `extra` defines it
    assert bad_breakpoints("@media (max-width: 700px) { a { b: c } }") == ["700px"]
    assert bad_breakpoints("@media (min-width: 40em) { a { b: c } }") == ["40em"]
    assert bad_breakpoints("@media (min-width: 601px) and (max-width: 1024px) { a { b: c } }") == []
    assert unknown_kotlin("SpoolwardenTheme.colors.accent SpoolwardenTheme.colors.nope") == ["colors.nope"]
    assert unknown_kotlin("SpoolwardenTheme.looks.x SpoolwardenTheme.type.data") == ["looks.x"]
    assert unknown_kotlin("SpoolwardenTheme.sizes.sideW SpoolwardenTheme.shapes.rL") == []
    nav_rail = sorted(n for n, t in THEMES if t["profile"]["nav"] == "rail")
    sel = ", ".join(f':root[data-look="{n}"] .nav' for n in nav_rail)
    assert profile_group_errors(f"/* profile: nav=rail */\n{sel} {{ a: b }}") == []
    assert profile_group_errors('/* profile: nav=rail */\n:root[data-look="nonesuch"] .nav { a: b }')
    assert profile_group_errors("/* profile: nav=bogus */\n.nav { a: b }")


# Test 6: the names of the two lists, checked in the sources, the sprite and the drawables.
ICON_NAMES = {
    "overview", "printer", "recent", "devices", "presets", "features", "settings", "flash", "updates", "logs",
    "lock", "lock-open", "shield", "sun", "moon", "half-circle",
    "plus", "pencil", "trash", "refresh", "more", "close", "check", "copy", "download", "upload", "undo", "search",
    "chevron", "warning", "info", "error", "camera", "tag", "scale", "spool", "plug", "wifi-off", "clock", "spoolwarden",
}
STATUS_NAMES = {"filled", "hollow", "triangle", "octagon", "half", "diamond"}
SVG = "{http://www.w3.org/2000/svg}"
DRAWABLES = Path("android/app/src/main/res/drawable")


# What a path may set (the design, platform mapping, "Drawing"): icons nothing (the symbol carries the stroke); status shapes either a
# currentColor fill, or no fill with a currentColor stroke of width 2. The product mark may also fill in currentColor.
SHAPES = {"path", "circle", "rect", "line", "polyline", "polygon", "ellipse"}
GEOMETRY = {"d", "cx", "cy", "r", "rx", "ry", "x", "y", "width", "height", "x1", "y1", "x2", "y2", "points"}
ICON_ROOT = {"fill": "none", "stroke": "currentColor", "stroke-width": "1.75", "stroke-linecap": "round",
             "stroke-linejoin": "round"}                 # a source icon or symbol root, with its values
STATUS_FILLED = {"fill": "currentColor"}
STATUS_STROKED = {"fill": "none", "stroke": "currentColor", "stroke-width": "2", "stroke-linecap": "round",
                  "stroke-linejoin": "round"}


def path_errors(where, svg, icon, product=False):
    """What breaks the Drawing rule on the paths (and the root) of one icon or status shape."""
    errors = []
    for el in svg:
        tag = el.tag.rpartition("}")[2]
        if tag != "path":
            errors.append(f"{where}: <{tag}> is not a path")
        if tag not in SHAPES:
            continue
        attrs = {k: v for k, v in el.attrib.items() if k not in GEOMETRY}
        if icon:
            if product and attrs == STATUS_FILLED:
                continue
            allowed = {}
        else:
            allowed = STATUS_FILLED if attrs.get("fill") == "currentColor" else STATUS_STROKED
        if attrs != allowed:
            errors.append(f"{where}: a path sets {attrs or 'nothing'}, which the {'icon' if icon else 'status shape'} "
                          f"rule allows as {allowed or 'nothing'}")
    if not icon:
        root = {k: v for k, v in svg.attrib.items() if k not in ("viewBox", "id")}
        if root:
            errors.append(f"{where}: the root <svg> sets {root}")
    else:
        root = {k: v for k, v in svg.attrib.items() if k not in ("viewBox", "id")}
        extra = {k: v for k, v in root.items() if k not in ICON_ROOT}
        if extra:
            errors.append(f"{where}: the root sets {extra}, which the icon rule does not allow")
        for key, value in ICON_ROOT.items():
            if key == "fill" and product and "fill" not in root:
                continue                                 # the product mark may use fills
            if root.get(key) != value:
                errors.append(f'{where}: {key} is not "{value}"')
    return errors


def icon_errors(root):
    """Every way the icon folders under root break test 6; an empty list passes."""
    errors = []
    sprite = ET.parse(root / "icons" / "sprite.svg").getroot()
    for folder, names, icon in (("src", ICON_NAMES, True), ("status", STATUS_NAMES, False)):
        files = {f.stem: f for f in (root / "icons" / folder).glob("*.svg")}
        for name in sorted(names - set(files)):
            errors.append(f"icons/{folder}/{name}.svg is missing")
        for name in sorted(set(files) - names):
            errors.append(f"icons/{folder}/{name}.svg is not in the list")
        for name, f in sorted(files.items()):
            where, svg = f"icons/{folder}/{f.name}", ET.parse(f).getroot()
            if svg.get("viewBox") != "0 0 24 24":
                errors.append(f"{where}: viewBox")
            errors += path_errors(where, svg, icon, product=name == "spoolwarden")
        mark = "i-" if icon else "s-"
        for el in sprite:
            if el.get("id", "").startswith(mark):
                errors += path_errors(f"icons/sprite.svg #{el.get('id')}", el, icon, product=el.get("id") == "i-spoolwarden")
        want_ids = {mark + n for n in names}
        have_ids = {el.get("id") for el in sprite if el.get("id", "").startswith(mark)}
        if have_ids != want_ids:
            errors.append(f"sprite symbols differ for {folder}: {sorted(have_ids ^ want_ids)}")
        prefix = "sw_ic_" if icon else "sw_st_"
        want_files = {prefix + n.replace("-", "_") + ".xml" for n in names}
        have_files = {f.name for f in (root / DRAWABLES).glob(prefix + "*.xml")}
        if have_files != want_files:
            errors.append(f"drawables differ for {folder}: {sorted(have_files ^ want_files)}")
    return errors


def _icon_copy(tmp_path, name):
    root = tmp_path / name
    shutil.copytree(ROOT / "icons", root / "icons")
    (root / DRAWABLES).mkdir(parents=True)
    for f in (ROOT / DRAWABLES).glob("sw_*.xml"):
        shutil.copy(f, root / DRAWABLES / f.name)
    return root


def _plant(root, rel, old, new):
    f = root / rel
    text = f.read_text(encoding="utf-8")
    assert old in text, rel
    f.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


def test_icon_sources_sprite_and_drawables():
    assert icon_errors(ROOT) == []
    assert len(ICON_NAMES) == 40 and len(STATUS_NAMES) == 6


def test_icon_check_fails_on_plants(tmp_path):
    r = _icon_copy(tmp_path, "missing")
    (r / "icons" / "src" / "plus.svg").unlink()
    assert any("plus.svg is missing" in e for e in icon_errors(r))
    r = _icon_copy(tmp_path, "extra")
    shutil.copy(r / "icons" / "src" / "plus.svg", r / "icons" / "src" / "extra.svg")
    assert any("extra.svg is not in the list" in e for e in icon_errors(r))
    r = _icon_copy(tmp_path, "width")
    _plant(r, "icons/src/plus.svg", 'stroke-width="1.75"', 'stroke-width="2"')
    assert any("plus.svg: stroke-width" in e for e in icon_errors(r))
    r = _icon_copy(tmp_path, "circle")
    _plant(r, "icons/src/plus.svg", "<path", '<circle cx="12" cy="12" r="3"/>\n  <path')
    assert any("plus.svg: <circle> is not a path" in e for e in icon_errors(r))
    r = _icon_copy(tmp_path, "drawable")
    (r / DRAWABLES / "sw_ic_plus.xml").unlink()
    assert any("drawables differ" in e for e in icon_errors(r))
    for name, rel, old, new, want in (
            ("colour", "icons/src/plus.svg", "<path", '<path stroke="#000000"', "plus.svg: a path sets"),
            ("pathwidth", "icons/src/plus.svg", "<path", '<path stroke-width="3"', "plus.svg: a path sets"),
            ("pathfill", "icons/src/plus.svg", "<path", '<path fill="currentColor"', "plus.svg: a path sets"),
            ("style", "icons/src/plus.svg", "<path", '<path style="stroke:red"', "plus.svg: a path sets"),
            ("rootstroke", "icons/src/plus.svg", 'stroke="currentColor"', 'stroke="#000"', "plus.svg: stroke is not"),
            ("status", "icons/status/filled.svg", 'fill="currentColor"', 'fill="#ff0000"', "filled.svg: a path sets"),
            ("statuswidth", "icons/status/hollow.svg", 'stroke-width="2"', 'stroke-width="3"', "hollow.svg: a path sets"),
            ("statusstroke", "icons/status/hollow.svg", 'stroke="currentColor"', 'stroke="red"', "hollow.svg: a path sets"),
            ("statusroot", "icons/status/filled.svg", "<svg ", '<svg fill="red" ', "filled.svg: the root"),
            ("symbolstroke", "icons/sprite.svg", '<symbol id="i-plus" viewBox="0 0 24 24" fill="none" stroke="currentColor"',
             '<symbol id="i-plus" viewBox="0 0 24 24" fill="none" stroke="red"', "sprite.svg #i-plus: stroke is not"),
            ("symbolwidth", "icons/sprite.svg", '<symbol id="i-plus" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"',
             '<symbol id="i-plus" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3"',
             "sprite.svg #i-plus: stroke-width is not"),
            ("symbolroot", "icons/sprite.svg", '<symbol id="i-plus" ', '<symbol id="i-plus" stroke-opacity="0.5" ',
             "sprite.svg #i-plus: the root sets"),
            ("symbolrootcolor", "icons/sprite.svg", '<symbol id="i-plus" ', '<symbol id="i-plus" color="red" ',
             "sprite.svg #i-plus: the root sets"),
            ("symbolrootstyle", "icons/sprite.svg", '<symbol id="i-plus" ', '<symbol id="i-plus" style="stroke:red" ',
             "sprite.svg #i-plus: the root sets"),
            ("symbolrootfill", "icons/sprite.svg", '<symbol id="i-plus" viewBox="0 0 24 24" fill="none"',
             '<symbol id="i-plus" viewBox="0 0 24 24" fill="red"', "sprite.svg #i-plus: fill is not"),
            ("symbolcircle", "icons/sprite.svg", '<path d="M12 5v14 M5 12h14"/>',
             '<circle cx="12" cy="12" r="3" fill="red"/>\n    <path d="M12 5v14 M5 12h14"/>', "sprite.svg #i-plus: a path sets"),
            ("symbolrect", "icons/sprite.svg", '<path d="M12 5v14 M5 12h14"/>',
             '<rect x="1" y="1" width="2" height="2" stroke="red"/>\n    <path d="M12 5v14 M5 12h14"/>',
             "sprite.svg #i-plus: a path sets"),
            ("symbolshape", "icons/sprite.svg", '<path d="M12 5v14 M5 12h14"/>',
             '<circle cx="12" cy="12" r="3"/>\n    <path d="M12 5v14 M5 12h14"/>', "sprite.svg #i-plus: <circle> is not a path"),
            ("rectchild", "icons/src/plus.svg", "<path", '<rect x="1" y="1" width="2" height="2" style="fill:red"/>\n  <path',
             "plus.svg: a path sets"),
            ("rootfill", "icons/src/plus.svg", 'fill="none"', 'fill="red"', "plus.svg: fill is not"),
            ("rootstyle", "icons/src/plus.svg", "<svg ", '<svg style="color:red" ', "plus.svg: the root sets"),
            ("rootcolor", "icons/src/plus.svg", "<svg ", '<svg color="red" ', "plus.svg: the root sets"),
            ("productfill", "icons/src/spoolwarden.svg", 'fill="none"', 'fill="#ff0000"', "spoolwarden.svg: fill is not"),
            ("productstyle", "icons/src/spoolwarden.svg", "<svg ", '<svg style="fill:red" ', "spoolwarden.svg: the root sets"),
            ("sprite", "icons/sprite.svg", '<path d="M12 5v14 M5 12h14"/>', '<path stroke="red" d="M12 5v14 M5 12h14"/>',
             "sprite.svg #i-plus: a path sets")):
        r = _icon_copy(tmp_path, name)
        _plant(r, rel, old, new)
        assert any(want in e for e in icon_errors(r)), name
