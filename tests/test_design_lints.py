"""Lint checks of the design, accessibility section 15 (AUT-2, AUT-3, AUT-4, AUT-6, AUT-7) and of
the design, platform mapping 3.4 test 5, one test function per lint.

They read the web sources (`setup_static/*`, `web/static/*`, `web-shared/*`) and the app's Kotlin (see test_design_sources.py). Today's
findings are in the allow-lists next to this file, one line each: `<path> | <finding> | <count> | <reason>`, the count
being the number of findings of that kind in that file. A finding outside its allow-list fails, more findings than the
count fail (a new `confirm()` in a listed file), and so do fewer, or none (the line must be lowered or dropped, and open point 4), so a step that rewrites a file removes that file's lines.
"""
import re
import warnings
from pathlib import Path

from allowlist_files import text as allowlist_text
from test_design_sources import ROOT, _kotlin_sources, _web_sources

TESTS = ROOT / "tests"
LITERAL_ALLOWLIST = TESTS / "allowlists" / "literal"
DIALOG_ALLOWLIST = TESTS / "allowlists" / "dialog"
FIELD_ALLOWLIST = TESTS / "allowlists" / "field"
PRESS_ALLOWLIST = TESTS / "allowlists" / "press"
WORDS_ALLOWLIST = TESTS / "allowlists" / "words"
ACCENT_ALLOWLIST = TESTS / "allowlists" / "accent"

# The field component: inside this file only the bodies of these builders may create fields; each renders a
# visible label.
FIELD_COMPONENT_FILE = "web-shared/components-forms.js"
FIELD_BUILDERS = ("createFieldControl", "field", "check", "toggle", "segmented")
TOKEN_CSS = frozenset({"tokens.css"})       # the generated token block: literals belong there (foundations 12.5)

# ---- Reading the sources ----

# Strings whose content stays visible in the "code view" of a script, so the lints can match them
KEPT_STRINGS = {"alert", "confirm", "prompt", "input", "select", "textarea", "pointerdown", "mousedown", "touchstart"}


class _Scan:
    """Walks a script or Kotlin file once. `code` is the text with comments, regular expressions and string contents
    blanked (newlines kept, so offsets and line numbers stay); `literals` is [(content, line)] of every string."""

    def __init__(self, text, js):
        self.t, self.js, self.n = text, js, len(text)
        self.code = list(text)
        self.plain = list(text)          # comments and regular expressions blanked, strings kept
        self.literals = []
        self._code(0, False)

    def _blank(self, a, b, plain=True):
        for k in range(a, min(b, self.n)):
            if self.code[k] != "\n":
                self.code[k] = " "
                if plain:
                    self.plain[k] = " "

    def _line(self, i):
        return self.t.count("\n", 0, i) + 1

    def _regex_ok(self, i):
        # Disambiguate JS /regex/ literals from division by checking the prior non-space token.
        j = i - 1
        while j >= 0 and self.t[j] in " \t":
            j -= 1
        if j < 0 or self.t[j] in "(,=:[!&|?{};\n":
            return True
        m = re.search(r"(return|typeof|case)$", self.t[max(0, j - 6):j + 1])
        return bool(m)

    def _regex(self, i):
        # Scan a JS /regex/flags literal until an unescaped '/' outside [...] or newline.
        j, in_class = i + 1, False
        while j < self.n and self.t[j] != "\n":
            c = self.t[j]
            if c == "\\":
                j += 1
            elif c == "[":
                in_class = True
            elif c == "]":
                in_class = False
            elif c == "/" and not in_class:
                j += 1
                while j < self.n and self.t[j].isalpha():
                    j += 1
                return j
            j += 1
        return i + 1

    def _code(self, i, nested):
        # Main scanner: walk top-level or nested ${...} code; when nested, return after matching '}'.
        depth, t, n = 0, self.t, self.n
        while i < n:
            c = t[i]
            if t.startswith("//", i):
                j = t.find("\n", i)
                j = n if j < 0 else j
                self._blank(i, j)
                i = j
                continue
            if t.startswith("/*", i):
                j = t.find("*/", i + 2)
                j = n if j < 0 else j + 2
                self._blank(i, j)
                i = j
                continue
            if self.js and c == "/" and self._regex_ok(i):
                j = self._regex(i)
                self._blank(i, j)
                i = j
                continue
            if c in "'\"" or (self.js and c == "`"):
                i = self._string(i)
                continue
            if nested:
                if c == "{":
                    depth += 1
                elif c == "}":
                    if depth == 0:
                        return i + 1
                    depth -= 1
            i += 1
        return i

    def _string(self, i):
        # Scan '...', "...", JS `...`, or Kotlin """...""" strings, recursing into _code on ${...}.
        t, n = self.t, self.n
        q = t[i]
        triple = not self.js and t.startswith('"""', i)
        start = i
        i += 3 if triple else 1
        begin, parts = i, []
        while i < n:
            c = t[i]
            if triple and t.startswith('"""', i):
                break
            if not triple and c == q:
                break
            if c == "\n" and q != "`" and not triple:
                break
            if c == "\\" and not triple:
                i += 2
                continue
            if c == "$" and t.startswith("${", i) and (q == "`" or not self.js):
                parts.append(t[begin:i])
                i = self._code(i + 2, True)
                begin = i
                parts.append("${}")
                continue
            i += 1
        parts.append(t[begin:i])
        content = "".join(parts)
        self.literals.append((content, self._line(start)))
        if content not in KEPT_STRINGS:
            self._blank(begin, i, plain=False)
        return i + (3 if triple else 1)

    @property
    def code_text(self):
        return "".join(self.code)

    @property
    def plain_text(self):
        return "".join(self.plain)


def _line_of(text, pos):
    return text.count("\n", 0, pos) + 1


def _script_sources():
    return [f for f in _web_sources() if f.suffix == ".js" and f.name != "sw.js"] + \
           [f for f in _web_sources() if f.name == "sw.js"]


def _rel(f):
    return f.relative_to(ROOT).as_posix()


def _entries(path):
    """Allow-list lines as {(file, finding): (count, reason)}."""
    entries = {}
    for line in allowlist_text(path).splitlines():
        if line.strip() and not line.startswith("#"):
            parts = [x.strip() for x in line.split("|", 3)]
            assert len(parts) == 4 and all(parts) and parts[2].isdigit() and int(parts[2]) > 0, \
                f"{path.name}: a line needs a file, a finding, a count above 0 and a reason: {line!r}"
            key = (parts[0], parts[1])
            assert key not in entries, f"{path.name}: listed twice: {line!r}"
            entries[key] = (int(parts[2]), parts[3])
    return entries


def _verdict(found, allowlist):
    """found: {(file, finding): [lines]}. Returns (not listed or more than counted, counted but fewer or gone)."""
    allowed = _entries(allowlist)
    new, stale = [], []
    for (f, what), lines in sorted(found.items()):
        count = allowed.get((f, what), (0, ""))[0]
        if len(lines) > count:
            new.append(f"{f}:{lines[count]}: {what} ({len(lines)} found, {count} listed)")
    for (f, what), (count, _) in sorted(allowed.items()):
        n = len(found.get((f, what), []))
        if n < count:
            stale.append(f"{f} | {what} | listed {count}, found {n}")
    return new, stale


def _collect(files, finder):
    found = {}
    for f in files:
        for what, ln in finder(f.read_text(encoding="utf-8")):
            found.setdefault((_rel(f), what), []).append(ln)
    return found


def _assert_lint(found, allowlist):
    new, stale = _verdict(found, allowlist)
    assert not new, "not in the allow-list, or more than its count:\n" + "\n".join(new)
    assert not stale, f"in {allowlist.name} but fewer or no longer found, lower the count or drop the line:\n" + \
        "\n".join(stale)


# ---- AUT-2 / test 5: literal colours and values ----

NAMED_COLOURS = set("""aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet brown
burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan darkgoldenrod darkgray
darkgreen darkgrey darkkhaki darkmagenta darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen darkslateblue
darkslategray darkslategrey darkturquoise darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite
forestgreen fuchsia gainsboro ghostwhite gold goldenrod gray green greenyellow grey honeydew hotpink indianred indigo ivory
khaki lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan lightgoldenrodyellow lightgray lightgreen
lightgrey lightpink lightsalmon lightseagreen lightskyblue lightslategray lightslategrey lightsteelblue lightyellow lime
limegreen linen magenta maroon mediumaquamarine mediumblue mediumorchid mediumpurple mediumseagreen mediumslateblue
mediumspringgreen mediumturquoise mediumvioletred midnightblue mintcream mistyrose moccasin navajowhite navy oldlace olive
olivedrab orange orangered orchid palegoldenrod palegreen paleturquoise palevioletred papayawhip peachpuff peru pink plum
powderblue purple rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown seagreen seashell sienna silver skyblue
slateblue slategray slategrey snow springgreen steelblue tan teal thistle tomato turquoise violet wheat white whitesmoke
yellow yellowgreen""".split())
HEX_LITERAL = re.compile(r"#[0-9a-fA-F]{3,8}\b")
COLOUR_FN = re.compile(r"\b(rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(")
WORD = re.compile(r"[a-zA-Z]+")
LENGTH = re.compile(r"(?<![\w.#-])-?(?:\d+\.?\d*|\.\d+)(?:px|rem|em|vh|vw|dvh|dvw|svh|lvh|ch|pt|cm|mm|in)\b")
TIME = re.compile(r"(?<![\w.#-])(?:\d+\.?\d*|\.\d+)(?:ms|s)\b")
FUNC_LENGTH = re.compile(r"\b(?:calc|min|max|clamp)\(")
LENGTH_OK = {"0", "1px", "2px", "3px"}                  # hairline, focus ring and its offset, active mark
LINE_HEIGHT_OK = {"1.45", "1.25"}                       # foundations 4.2
DURATION_PROPS = ("transition", "animation")
CSS_RULE = re.compile(r"([^{}]*)\{([^{}]*)\}")
CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
CSS_STRING = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'")
CSS_URL = re.compile(r"url\([^)]*\)")
CUSTOM_NAME = re.compile(r"--[\w-]+")
KOTLIN_COLOR_CONST = re.compile(r"\bColor\.(?!Transparent\b|Unspecified\b)\w+")
KOTLIN_COLOR_FN = re.compile(r"\bColor\(\s*0x[0-9a-fA-F_]+")
KOTLIN_SP = re.compile(r"(?<![\w.])\d+(?:\.\d+)?\.sp\b")
KOTLIN_DP = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\.dp\b")
KOTLIN_EM = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\.em\b")


def _blank_keep_lines(m):
    return re.sub(r"[^\n]", " ", m.group(0))


def _plain_value(value):
    return re.sub(r"\s*!\s*important\s*$", "", value.strip().lower()).strip()


def _zero(token):
    return re.fullmatch(r"0+(\.0+)?[a-z]*", token) is not None


def _outline_off(prop, value):
    """outline: none / 0 / 0 none / none !important, and the longhands outline-style and outline-width."""
    tokens = _plain_value(value).split()
    if prop == "outline":
        return any(t in ("none", "hidden") or _zero(t) for t in tokens)
    if prop == "outline-style":
        return tokens in (["none"], ["hidden"])
    if prop == "outline-width":
        return len(tokens) == 1 and _zero(tokens[0])
    return False


SHADOW_LENGTH = re.compile(r"(?<![\w.#-])-?(?:\d+\.?\d*|\.\d+)[a-z]*(?![\w.-])")
FUNCTION = re.compile(r"[\w-]*\([^()]*\)")
FOCUS_PLAIN = re.compile(r":focus(?![\w-])")
PROGRAMMATIC_TYPE = r"(?:main|h[1-6])"             # elements that take focus from a script (a heading or main with tabindex -1)
PROGRAMMATIC_FOCUS = re.compile(r"(?:%s|:is\(\s*%s(?:\s*,\s*%s)*\s*\))(?![\w-])" % ((PROGRAMMATIC_TYPE,) * 3))


def _ring(shadow):
    """A box-shadow draws a ring unless it is none or every layer has only zero lengths ("0 0 0 0 var(--focus)" too);
    a layer with no length (var(--e2)) counts as a ring."""
    v = _plain_value(shadow)
    if v in ("", "none", "initial", "unset"):
        return False
    layers, depth, cur = [], 0, ""
    for c in v:
        depth += {"(": 1, ")": -1}.get(c, 0)
        if c == "," and depth == 0:
            layers.append(cur)
            cur = ""
        else:
            cur += c
    layers.append(cur)
    for layer in layers:
        while FUNCTION.search(layer):                  # a number inside var(), color-mix(), rgb() is no length
            layer = FUNCTION.sub(" ", layer)
        lengths = SHADOW_LENGTH.findall(layer)
        if not lengths or not all(_zero(x) for x in lengths):
            return True
    return False


def _draws_ring(decls):
    """Declarations (prop, value, ...) that draw a ring: an outline that is not off, or a box-shadow with a length."""
    return any(_ring(v) if p == "box-shadow" else p == "outline" and not _outline_off(p, v) for p, v, _, _ in decls)


def _focus_rings(text):
    """The selectors (spaces squeezed) of the rules of text that draw a ring."""
    out = set()
    for rule in CSS_RULE.finditer(text):
        decls = [(p.strip().lower(), v.strip(), 0, 0) for p, c, v in (x.partition(":") for x in rule.group(2).split(";")) if c]
        if _draws_ring(decls):
            out.update(_selector_list(rule.group(1)))
    return out


def _selector_list(selector):
    """The selectors of a rule's list (spaces squeezed), split at commas outside brackets and parentheses."""
    out, depth, cur = [], 0, ""
    for c in selector:
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(c, 0)
        if c == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += c
    out.append(cur)
    return [" ".join(x.split()) for x in out if x.strip()]


def _last_compound(sel):
    """The compound selector after the last combinator: the element that has the state."""
    depth, start = 0, 0
    for i, c in enumerate(sel):
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(c, 0)
        if depth == 0 and c in " >+~":
            start = i + 1
    return sel[start:]


def _focus_exempt(selector, rings):
    """A :focus rule that hides the outline is fine when every selector of its list either focuses a heading or main
    (the focused element is the last compound: `main a:focus` is a link), or has a :focus-visible twin that draws a
    ring. Any other [tabindex="-1"] needs the twin."""
    sels = _selector_list(selector)
    for sel in sels:
        if not FOCUS_PLAIN.search(_last_compound(sel)):
            return False
        if not PROGRAMMATIC_FOCUS.match(_last_compound(sel)) and FOCUS_PLAIN.sub(":focus-visible", sel) not in rings:
            return False
    return bool(sels)


def css_findings(text):
    """[(finding, line)] for component rules; tokens.css (the token block) is not read."""
    text = CSS_COMMENT.sub(_blank_keep_lines, text)
    out = []
    rings = _focus_rings(text)
    for rule in CSS_RULE.finditer(text):
        body, pos = rule.group(2), rule.start(2)
        decls = []
        for part in body.split(";"):
            prop, colon, value = part.partition(":")
            if colon:
                decls.append((prop.strip().lower(), value.strip(), pos + len(part) - len(part.lstrip()), pos))
            pos += len(part) + 1
        props = {d[0] for d in decls}
        for prop, value, at, _ in decls:
            ln = _line_of(text, at)
            plain = CUSTOM_NAME.sub(" ", CSS_URL.sub(" ", CSS_STRING.sub(" ", value)))
            for lit in HEX_LITERAL.findall(plain):
                out.append((lit.lower(), ln))
            for fn in COLOUR_FN.findall(plain):
                out.append((fn + "(", ln))
            for word in WORD.findall(plain):
                if word.lower() in NAMED_COLOURS:
                    out.append((word.lower(), ln))
            if prop == "font-size":
                if not re.fullmatch(r"var\(--fs-[a-z0-9]+\)|inherit", value):
                    out.append((f"font-size: {value}", ln))
            elif prop == "line-height":
                if not (re.fullmatch(r"var\(--lh-[a-z]+\)|inherit", value) or value in LINE_HEIGHT_OK):
                    out.append((f"line-height: {value}", ln))
            elif prop.startswith(DURATION_PROPS) or prop.endswith(("-duration", "-delay")):
                for lit in TIME.findall(plain):
                    if float(lit.rstrip("ms")) != 0:
                        out.append((f"duration {lit}", ln))
            elif prop == "opacity":
                try:
                    if 0 < float(value) < 1:
                        out.append((f"opacity: {value}", ln))
                except ValueError:
                    out.append((f"opacity: {value}", ln))
            elif _outline_off(prop, value) and not any(_ring(v) for p, v, _, _ in decls if p == "box-shadow")                     and not _focus_exempt(rule.group(1), rings):
                out.append((f"{prop}: {_plain_value(value)}", ln))
            if prop not in ("font-size", "line-height") and not prop.startswith(DURATION_PROPS):
                if not (FUNC_LENGTH.search(plain) and "var(" in value):
                    for lit in LENGTH.findall(plain):
                        if lit not in LENGTH_OK and not re.fullmatch(r"-?0(\.0+)?[a-z]+", lit):
                            out.append((lit, ln))
    return out


def kotlin_findings(text):
    code = _Scan(text, js=False).code_text
    code = "\n".join("" if ln.lstrip().startswith(("import ", "package ")) else ln for ln in code.split("\n"))
    out = []
    for rx in (KOTLIN_COLOR_FN, KOTLIN_COLOR_CONST, KOTLIN_SP):
        out += [(re.sub(r"\s+", "", m.group(0)), _line_of(code, m.start())) for m in rx.finditer(code)]
    for rx, ok in ((KOTLIN_DP, {0, 1, 2, 3}), (KOTLIN_EM, {0.05})):
        out += [(m.group(0), _line_of(code, m.start())) for m in rx.finditer(code) if float(m.group(1)) not in ok]
    return out


def _literal_sources():
    css = [f for f in _web_sources() if f.suffix == ".css" and f.name not in TOKEN_CSS]
    return css, _kotlin_sources()


def test_no_literal_values_in_components():
    css, kt = _literal_sources()
    found = _collect(css, css_findings)
    found.update(_collect(kt, kotlin_findings))
    _assert_lint(found, LITERAL_ALLOWLIST)


# ---- AUT-2 / CON-9: --accent only as the fill of a labelled part ----

ACCENT_USE = re.compile(r"var\(\s*--accent\s*[,)]")
# the labelled fills of the design, accessibility CON-9, by their class in the design, components: the main button, the skip link, the icon tile of
# the current section in the list navigation (the chosen segment is --accent-soft with --accent-text, the design, components)
LABELLED_FILLS = ("btn--primary", "skip", "nav__icon")
LABELLED_FILL = re.compile(r"\.(?:" + "|".join(re.escape(c) for c in LABELLED_FILLS) + r")(?![\w-])")


def accent_findings(text):
    """[(finding, line)]: a rule using var(--accent) with a selector that is not a labelled fill."""
    text = CSS_COMMENT.sub(_blank_keep_lines, text)
    out = []
    for rule in CSS_RULE.finditer(text):
        selector, body = rule.group(1), rule.group(2)
        if not ACCENT_USE.search(body):
            continue
        for sel in selector.split(","):
            sel = " ".join(sel.split())
            if sel and not LABELLED_FILL.search(sel):
                out.append((f"var(--accent) in {sel}", _line_of(text, rule.start(2))))
    return out


def test_accent_only_on_labelled_fills():
    css, _ = _literal_sources()
    _assert_lint(_collect(css, accent_findings), ACCENT_ALLOWLIST)


# ---- AUT-3: native dialogs; AUT-4: fields outside the field component; AUT-6: press-down handlers ----

DIALOG_CALL = re.compile(r"(?<![\w$.])(?:(?:window|self|globalThis)\s*\.\s*)?(alert|confirm|prompt)\s*\(")
DIALOG_BRACKET = re.compile(r"\b(?:window|self|globalThis)\s*\[\s*['\"`](alert|confirm|prompt)['\"`]\s*\]")
FIELD_CREATE = re.compile(r"\(\s*['\"`](input|select|textarea)['\"`]")
FIELD_MARKUP = re.compile(r"<(input|select|textarea)\b", re.I)
PRESS = re.compile(r"(?<![\w-])(?:on)?(pointerdown|mousedown|touchstart)\b")
FIELD_BUILDER = re.compile(r"\bfunction\s+(?:%s)\s*\([^)]*\)\s*\{" % "|".join(FIELD_BUILDERS))
EMPTY_LABEL = re.compile(r"(?<![\w$])(label|legend)\s*:\s*(['\"`])\2")     # a builder's label given as ""


def dialog_findings(text):
    code = _Scan(text, js=True).code_text
    return [(m.group(1), _line_of(code, m.start())) for rx in (DIALOG_CALL, DIALOG_BRACKET) for m in rx.finditer(code)]


def _builder_lines(code):
    """The line ranges of the field builders' bodies."""
    spans = []
    for m in FIELD_BUILDER.finditer(code):
        depth, i = 0, m.end() - 1
        while i < len(code):
            depth += {"{": 1, "}": -1}.get(code[i], 0)
            if depth == 0:
                break
            i += 1
        spans.append((_line_of(code, m.start()), _line_of(code, i)))
    return spans


def field_findings(text, builders=False):
    """Fields made outside the field component; with builders=True, the builders' bodies are the field component."""
    scan = _Scan(text, js=True)
    code = scan.code_text
    out = [(m.group(1), _line_of(code, m.start())) for m in FIELD_CREATE.finditer(code)]
    out += [(m.group(1).lower(), ln) for content, ln in scan.literals for m in FIELD_MARKUP.finditer(content)]
    spans = _builder_lines(code) if builders else []
    return [(w, ln) for w, ln in out if not any(a <= ln <= b for a, b in spans)]


def empty_label_findings(text):
    code = _Scan(text, js=True).code_text
    return [(f"empty {m.group(1)}", _line_of(code, m.start())) for m in EMPTY_LABEL.finditer(code)]


# also a conditional value (role: o.alert ? "alert" : null) and the property (el.ariaLive = "assertive")
ASSERTIVE = re.compile(
    r"""role['"`]?\s*[=:,][^,;{}\n]*?[\\'"`]+\s*(alert)(?![\w-])|"""
    r"""(?:aria-live['"`]?|ariaLive)\s*[=:,][^,;{}\n]*?[\\'"`]+\s*(assertive)(?![\w-])""")


def assertive_findings(text):
    """[(finding, line)] for every role="alert" and aria-live="assertive" (SR-19); a report for review, not a failure."""
    plain = _Scan(text, js=True).plain_text
    return [('role="alert"' if m.group(1) else 'aria-live="assertive"', _line_of(plain, m.start()))
            for m in ASSERTIVE.finditer(plain)]


def press_findings(text):
    code = _Scan(text, js=True).code_text
    return [(m.group(1), _line_of(code, m.start())) for m in PRESS.finditer(code)]


def test_no_native_dialogs():
    _assert_lint(_collect(_script_sources(), dialog_findings), DIALOG_ALLOWLIST)


def test_fields_only_through_the_field_component():
    found = {}
    for f in _script_sources():
        for what, ln in field_findings(f.read_text(encoding="utf-8"), builders=_rel(f) == FIELD_COMPONENT_FILE):
            found.setdefault((_rel(f), what), []).append(ln)
    _assert_lint(found, FIELD_ALLOWLIST)


def test_field_component_never_gets_an_empty_label():
    found = _collect(_script_sources(), empty_label_findings)
    assert not found, "a field with an empty label (07 AUT-4):\n" + "\n".join(f"{f}:{ln}: {w}" for (f, w), lns in found.items() for ln in lns)


def test_no_press_down_handlers():
    _assert_lint(_collect(_script_sources(), press_findings), PRESS_ALLOWLIST)


def test_assertive_announcements_are_reported():
    """AUT-6 / SR-19: lists every role="alert" and aria-live="assertive" for the reviewer; the list shows in the
    warnings summary of a test run and never fails it."""
    found = _collect(_script_sources(), assertive_findings)
    report = [f"{f}:{ln}: {what}" for (f, what), lns in sorted(found.items()) for ln in lns]
    if report:
        warnings.warn("SR-19 assertive announcements for review:\n" + "\n".join(report), stacklevel=1)


# ---- AUT-7: the words lint ----

# Internal words (LNG-1), the old names of the "Was" column of foundations 2, "color" (LNG-7) and the "Never" column of
# the shared wording table. (finding, pattern); matched on whole words inside a string literal.
BANNED = [
    ("ai_intake", r"ai_intake"), ("gcode_state", r"gcode_state"), ("module", r"modules?"), ("endpoint", r"endpoints?"),
    ("job id", r"job[ _-]?ids?"), ("dry run", r"dry[ _-]?runs?"),
    ("filament-kit", r"filament-kit"), ("the server", r"the server"), ("the kit", r"the kit"),
    ("setup page", r"setup page"), ("setup console", r"setup console"), ("phone web app", r"phone web app"),
    ("android app", r"android app"), ("intake station", r"intake station"), ("intake panel", r"intake panel"),
    ("printer station", r"printer station"), ("bench reader", r"bench reader"), ("nfc reader", r"nfc reader"),
    ("ai intake", r"(?:local )?ai intake"), ("intake history", r"intake history"), ("intake", r"intakes?"),
    ("presets", r"(?<!slicer )presets"), ("printer pack", r"printer pack"),
    ("filament library", r"filament library"), ("pc sync", r"pc sync"), ("all-in-one", r"all-in-one"),
    ("color", r"colors?"),
    ("gross weight", r"gross weight"), ("weight on the scale", r"weight on the scale"),
    ("scale weight", r"scale weight"), ("retry", r"retry"), ("blank =", r"blank ="),
    ("empty = chosen automatically", r"empty = chosen automatically"), ("profile", r"profiles?"),
    ("unfinished add", r"unfinished adds?"),
]
BANNED_RX = [(name, re.compile(r"(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])" % pat, re.I)) for name, pat in BANNED]
HMS = re.compile(r"(?<![A-Za-z0-9])HMS(?![A-Za-z0-9])")
# a whole button or link text (LNG-2), compared without case ("OK" only as a capital OK), surrounding space and punctuation; the old mode words
# server and station only as a whole text (the choice of a Setup), so "Hub server address" stays free
WHOLE_TEXTS = {"here", "click here", "server", "station"}
WHOLE_EDGE = " \t\r\n.,;:!?'\"\u2026\u2019()[]-"


_DOTTED = re.compile(r"(?<![A-Za-z0-9])\.|\.(?![A-Za-z0-9])")    # a dot without a letter or digit on each side


def _is_identifier(content):
    """Single-token paths, URLs, and snake_case / dotted identifiers (no whitespace) are internal keys, not UI text. A
    dot counts only inside a dotted name ("local_intake.url", "updates/app.apk"): a word with a full stop ("Modules.")
    or dots of its own ("Retry...") is a text."""
    s = content.strip()
    if not s or any(c.isspace() for c in s):
        return False
    return s.startswith(("/", "#")) or "://" in s or "_" in s or ("." in s and not _DOTTED.search(s))


def word_findings_in(content):
    if _is_identifier(content):
        return []
    out = [name for name, rx in BANNED_RX if rx.search(content)]
    if HMS.search(content):
        out.append("HMS")
    whole = content.strip(WHOLE_EDGE)
    if whole == "OK":                      # with its case: "ok" is a status kind, not a button text
        out.append('"OK"')
    elif whole.lower() in WHOLE_TEXTS:
        out.append('"%s"' % whole.lower())
    return out


def word_findings(text, js):
    return [(w, ln) for content, ln in _Scan(text, js).literals for w in word_findings_in(content)]


def test_ui_words():
    found = _collect(_script_sources(), lambda t: word_findings(t, True))
    found.update(_collect(_kotlin_sources(), lambda t: word_findings(t, False)))
    _assert_lint(found, WORDS_ALLOWLIST)


# ---- The lints fail on plants ----

def test_plants_are_found():
    assert [w for w, _ in accent_findings(".toggle:checked { background: var(--accent) }")] == \
        ["var(--accent) in .toggle:checked"]
    assert accent_findings(".btn--primary, .skip:focus { background: var(--accent); color: var(--on-accent) }") == []
    assert accent_findings("a { color: var(--accent-text); border-color: var(--accent-hover) }") == []
    assert [w for w, _ in accent_findings("@media (max-width: 600px) { .bar, .btn--primary { fill: var(--accent) } }")] \
        == ["var(--accent) in .bar"]
    assert [w for w, _ in accent_findings(".segmented__input:checked+.segmented__option { background: var(--accent) }")] == \
        ["var(--accent) in .segmented__input:checked+.segmented__option"]
    assert dialog_findings("if (confirm('x')) y();") == [("confirm", 1)]
    assert [w for w, _ in dialog_findings("window.prompt('a'); self.alert(1); globalThis.confirm(2)")] == \
        ["prompt", "alert", "confirm"]
    assert dialog_findings('window["confirm"](x)') == [("confirm", 1)]
    assert dialog_findings("// confirm(x)\nconst s = 'confirm(';\nuser.confirm(1); myconfirm(2)") == []
    assert [w for w, _ in field_findings("h('input', {})")] == ["input"]
    assert [w for w, _ in field_findings("document.createElement(\"select\")")] == ["select"]
    assert [w for w, _ in field_findings("el.innerHTML = `<div><textarea></textarea></div>`")] == ["textarea"]
    assert field_findings("h('inputs', {}); const s = 'input';") == []
    component = "function field(o) {\n  h('input', { x: `${a}` });\n}\nconst x = h('input');\nconst y = '<select>';"
    assert field_findings(component, builders=True) == [("input", 4), ("select", 5)]
    assert [w for w, _ in empty_label_findings("SW.field({ label: '' }); SW.segmented({ legend: \"\" })")] == \
        ["empty label", "empty legend"]
    assert empty_label_findings("SW.field({ label: 'Name' }); SW.check({ label })") == []
    assert [w for w, _ in press_findings("el.addEventListener('pointerdown', f); b.onmousedown = f;")] == \
        ["pointerdown", "mousedown"]
    assert [w for w, _ in press_findings("h('b', { on: { touchstart: f } })")] == ["touchstart"]
    assert press_findings("el.addEventListener('click', f); // pointerdown")  == []
    assert [w for w, _ in css_findings("a { color: #FFF; background: rgba(0, 0, 0, .5) }")] == ["#fff", "rgba("]
    assert [w for w, _ in css_findings("a { border: 1px solid white; color: transparent }")] == ["white"]
    assert [w for w, _ in css_findings("a { font-size: 14px; line-height: 20px; transition: opacity .2s }")] == \
        ["font-size: 14px", "line-height: 20px", "duration .2s"]
    assert css_findings("a { font-size: var(--fs-m); line-height: 1.45; transition: color var(--t); margin: 0 }") == []
    assert [w for w, _ in css_findings("a { padding: 12px; margin: calc(var(--s2) + 1px); gap: 3px }")] == ["12px"]
    assert [w for w, _ in css_findings("a { opacity: .6 } b { outline: none }")] == ["opacity: .6", "outline: none"]
    assert css_findings("a:focus-visible { outline: none; box-shadow: inset 0 0 0 2px var(--focus) }") == []
    for decl in ("outline: none; box-shadow: none", "outline: none !important", "outline-style: none", "outline: 0 none",
                 "OUTLINE:NONE", "outline: 0px", "outline-width: 0", "outline: solid 0", "outline: 0 solid", "outline: 1px solid 0",
                 "outline: none; box-shadow: 0 0 0 0 var(--focus)", "outline: none; box-shadow: 0px 0px 0px 0px var(--focus)",
                 "outline: none; box-shadow: 0 0 0 0 var(--focus), 0 0 0 0 var(--bad)"):
        assert len(css_findings("a:focus { %s }" % decl)) == 1, decl
    assert css_findings("a:focus { outline: 2px solid var(--focus); box-shadow: none }") == []
    assert css_findings("a:focus { outline: none; box-shadow: 0 0 0 0 var(--focus), 0 0 0 2px var(--focus) }") == []
    # a :focus rule that hides the outline: fine on a programmatic-focus target, or when the :focus-visible twin draws a ring
    assert css_findings('main[tabindex="-1"]:focus { outline: none }') == []
    assert css_findings(':is(main,h1)[tabindex="-1"]:focus { outline: none; box-shadow: none }') == []
    assert css_findings("main:focus { outline: none }") == []
    assert css_findings(".m:focus { outline: none } .m:focus-visible { box-shadow: inset 0 0 0 2px var(--focus) }") == []
    assert css_findings(".m:focus { outline: none } .m:focus-visible { outline: 2px solid var(--focus) }") == []
    assert [w for w, _ in css_findings(".m:focus { outline: none }")] == ["outline: none"]
    assert [w for w, _ in css_findings(".m:focus { outline: none } .m:focus-visible { box-shadow: 0 0 0 0 var(--focus) }")] == ["outline: none"]
    assert [w for w, _ in css_findings(".m:focus { outline: none } .n:focus-visible { outline: 2px solid var(--focus) }")] == ["outline: none"]
    for sel in ('main a:focus', 'a:focus, main:focus', '[tabindex="-1"] a:focus', '.x[tabindex="-1"]:focus',
                '[tabindex="-1"]:focus', 'main:focus, .x:focus', ':is(main, a):focus', 'main > a:focus'):
        assert len(css_findings(sel + " { outline: none }")) == 1, sel
    for sel in ('main:focus', 'h2:focus', 'main:focus, h1:focus', 'main h1:focus', ':is(main,h1,h6)[tabindex="-1"]:focus'):
        assert css_findings(sel + " { outline: none }") == [], sel
    assert css_findings('.x[tabindex="-1"]:focus, .y:focus { outline: none } .x[tabindex="-1"]:focus-visible, '
                        '.y:focus-visible { outline: 2px solid var(--focus) }') == []
    assert len(css_findings("a:focus { outline: none; box-shadow: 0 0 0 0 color-mix(in srgb, var(--focus) 50%, transparent) }")) == 1
    assert len(css_findings("a:focus { outline: none; box-shadow: 0 0 0 2px color-mix(in srgb, var(--focus) 50%, transparent) }")) == 0
    assert len(css_findings(".shell_main:focus { outline: none } .xmain:focus { outline: none }")) == 2
    assert css_findings("a:focus { outline: none !important; box-shadow: inset 0 0 0 2px var(--focus) }") == []
    src = "el.setAttribute('role', 'alert'); h('div', { role: 'alert' }); // role=\"alert\""
    assert assertive_findings(src) == [('role="alert"', 1), ('role="alert"', 1)]
    src = "e.innerHTML = `<p role=\"alert\">x</p><b aria-live='assertive'>`;"
    assert [w for w, _ in assertive_findings(src)] == ['role="alert"', 'aria-live="assertive"']
    assert assertive_findings('h("p", { role: "alertdialog", "aria-live": "polite" }); // aria-live="assertive"') == []
    assert assertive_findings('e.setAttribute("aria-live", "assertive")') == [('aria-live="assertive"', 1)]
    assert assertive_findings('h("div", { role: o.alert ? "alert" : null })') == [('role="alert"', 1)]
    assert assertive_findings("h('div', { role: o.quiet ? null : 'alert' })") == [('role="alert"', 1)]
    assert assertive_findings('e.setAttribute("role", o.alert ? "alert" : "status")') == [('role="alert"', 1)]
    assert assertive_findings('el.ariaLive = "assertive"; el.ariaLive = "polite"') == [('aria-live="assertive"', 1)]
    assert assertive_findings('h("p", { role: "button", title: "alert" })') == []
    assert [w for w, _ in kotlin_findings("val c = Color(0xFF112233); val d = Color.White; val e = Color.Transparent")] \
        == ["Color(0xFF112233", "Color.White"]
    assert [w for w, _ in kotlin_findings("Modifier.padding(12.dp, 0.dp, 2.dp); fontSize = 14.sp; x = 0.05.em")] == \
        ["14.sp", "12.dp"] or sorted(w for w, _ in kotlin_findings("p(12.dp, 0.dp); fontSize = 14.sp")) == ["12.dp", "14.sp"]
    assert word_findings_in("Modules") == ["module"]
    assert word_findings_in("Set the color of the dry run") == ["dry run", "color"] or \
        sorted(word_findings_in("Set the color of the dry run")) == ["color", "dry run"]
    assert word_findings_in("OK") == ['"OK"'] and word_findings_in("HMS error") == ["HMS"]
    assert word_findings_in("Click here") == ['"click here"']
    assert [word_findings_in(s) for s in ("OK", "HERE", "Click here.", " OK! ", "Server", "station")] == [['"OK"'], ['"here"'], ['"click here"'], ['"OK"'], ['"server"'], ['"station"']]
    assert [word_findings_in(s) for s in ("ok", "Ok", "oK")] == [[], [], []]
    assert word_findings("var kind = 'ok'; var t = \"ok\"", True) == []
    assert word_findings_in("Intake") == ["intake"] and word_findings_in("Open intake") == ["intake"]
    assert word_findings_in("Presets") == ["presets"] and word_findings_in("Slicer presets") == []
    assert word_findings_in("Okay, Hub address, here and there") == []
    assert word_findings_in("Features, Colour, okay, hereby, Retrying") == []
    assert word_findings_in("local_intake") == [] and word_findings_in("/intake") == []
    assert word_findings_in("local_intake.url") == [] and word_findings_in("the local_intake failed") == ["intake"]
    assert [word_findings_in(s) for s in ("Modules.", "Station.", "Presets.", "Retry...")] == \
        [["module"], ['"station"'], ["presets"], ["retry"]]
    assert word_findings_in("updates/filament-kit.apk") == [] and word_findings_in("Modules.json") == []
    assert [w for w, _ in word_findings('h("button", { textContent: "Modules" })', True)] == ["module"]
    assert [w for w, _ in word_findings('Text("OK")', False)] == ['"OK"']


def test_counts_may_only_go_down(tmp_path):
    lst = tmp_path / "list.txt"
    lst.write_text("# c\na.js | confirm | 2 | reason | with a bar\n", encoding="utf-8")
    assert _verdict({("a.js", "confirm"): [3, 9]}, lst) == ([], [])
    new, stale = _verdict({("a.js", "confirm"): [3, 9, 20]}, lst)
    assert new == ["a.js:20: confirm (3 found, 2 listed)"] and stale == []
    new, stale = _verdict({("a.js", "confirm"): [3]}, lst)
    assert new == [] and stale == ["a.js | confirm | listed 2, found 1"]
    assert _verdict({}, lst)[1] == ["a.js | confirm | listed 2, found 0"]
    new, _ = _verdict({("a.js", "confirm"): [3, 9], ("b.js", "confirm"): [1]}, lst)
    assert new == ["b.js:1: confirm (1 found, 0 listed)"]
    for bad in ("a.js | confirm | reason\n", "a.js | confirm | 0 | reason\n", "a.js | confirm | x | reason\n"):
        lst.write_text(bad, encoding="utf-8")
        try:
            _entries(lst)
        except AssertionError:
            continue
        raise AssertionError(bad)
