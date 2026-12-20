"""Taking passwords, tokens, codes and private keys out of text, by their shape. Addresses, serials and names are not its
concern (`redact.text` hides those as well).

How to extend in 2 steps:
1. Add the name to `_NAME` (a value may have several words, or one) or the key's own form to `_KEYS`.
2. Add a line that must lose its value and a harmless one to server/tests/test_redact_secrets.py.

Every step reads a text from its start to its end, and what is hidden is never read again, so the time grows with
the size of the text only. A value that may go on is hidden forward: the result for the start of a log does not change
when the log grows, because a page reads a running job's log in pieces. One thing is known only later: the rest of a
private key whose start was cut off. Its lines show until the end of the key comes, within KEY_LINES lines, and are hidden
from then on.
"""
from __future__ import annotations

import re

from .advice import ADVICE

HIDDEN = "<hidden>"     # what stands in place of a hidden value
SPAN = 60               # how many lines a value may go on; a reader of a part of a log takes that many lines before it too
_LOOK = 96              # how far around a name is looked for what it belongs to (an option, a query, a plain word)

# the keys of other services and of this Hub, known by their first letters; also signed web tokens
_KEYS = re.compile(r"(?<![A-Za-z0-9])(?:sk-ant-[\w-]+|gh[pousr]_\w+|github_pat_\w+|glpat-[\w-]+|xox[a-z]-[\w-]+|AKIA[0-9A-Z]{16}"
                   r"|AIza[\w-]{30,}|fk[as]_[\w-]{16,})|(?<![\w-])eyJ[\w-]{8,}\.[\w-]+(?:\.[\w-]*)*|\bfkit://(?:(?!fk\w\w://)[^\s\"'<>)?])*\?[^\s\"'<>)]+")
_KEY_STARTS = ("sk-ant-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-", "xox", "AKIA", "AIza", "fka_", "fks_", "it://", "eyJ")       # every match of `_KEYS` holds one of these
# Every match of `_NAME` holds one of these. Looking for them is much faster than `_NAME`, which then reads their lines only.
_HINTS = ("pass", "pwd", "psk", "_pw", "secret", "token", "key", "code", "authorization", "cookie", "bearer", "ticket=", "sig=",
          "signature=", "auth=", "session=")
# A name of a secret with what joins it to its value. Each kind of name has its own group: what a value looks like depends on it.
_NAME = re.compile(
    # a value of several words is possible
    r"(?:(?P<words>passwords?|passwd|pass[_ -]?phrase|passcode|(?<=_)pass|(?<![a-z])(?:pwd|psk)|(?<=[a-z]_)(?:pw|key_?pass)|secret)"
    # a value of one word
    r"|(?P<word>token|(?:api|access|secret|private|master|encryption|signing|session|shared|auth)[_ -]?key)"
    # a code a person types, also in groups
    r"|(?P<code>(?:setup|pairing|access|enrol(?:l?ment)?|recovery|mfa|verification|one[_ -]?time|otp|totp)[_ -]?code)"
    r"|(?P<auth>(?<![a-z])(?:proxy-)?authorization)|(?P<cookie>(?<![a-z])(?:set-)?cookie)|(?P<bearer>(?<![a-z])bearer)"
    r"|(?P<query>(?<=[?&#])(?:code|ticket|sig|signature|auth|session|key)(?==)))"
    r"(?:_?(?:hash|digest|value))?(?P<whom> for [^\s:=]{1,64}(?=:))?"
    r"(?:(?P<quote>\\*[\"'])?(?:[ \t]*(?P<sign>[:=]{1,2}>?)[ \t]*|(?P<list>,[ \t]*)(?=b?\\*[\"']))"
    r"|(?P<tag>>)|(?P<gap>[ \t]+)(?=\S)|(?P<end>[ \t\r]*\Z))")
_OPTION = re.compile(r"--(?:[a-z0-9]+[_-])*$")      # before a name: it is an option of a command line
_QUERY = re.compile(r"[?&][\w.-]*$")                # before a name: it is a field of an address or of a form
_TAG = re.compile(r"<[\w:.-]*$")                    # before a name: it is an opening tag
_OPEN = re.compile(r"[bruf]{0,2}(\"\"\"|'''|\\*[\"'])", re.I)      # a quoted value begins
_SCHEME = re.compile(r"(?:bearer|basic|token|apikey|negotiate|ntlm)[ \t]+(?=\S)")      # before the value of an authorization
_SCHEME_ALONE = re.compile(r"(?:bearer|basic|token|apikey|negotiate|ntlm)[ \t\r]*")       # the same, with the value in the next line
_SIGN_BELOW = re.compile(r"[:=]{1,2}>?(?![:=])[ \t]*")      # the sign in the line below a name; a row of them underlines a title
_WORD = re.compile(r"[^\s&\"']*")                   # a value of one word
_FIELD = re.compile(r"[^\s&\"'<>]*")                # a value in an address or a form
_ITEM = re.compile(r"[^,}\]\n]*")                   # a value without quotes after a name in quotes
_CODE = re.compile(r"[^\s&\"'()<>,;]*(?: [0-9]{2,4}(?![\w.:-]))*")      # a typed code, also as `123 456`
_OTHER = re.compile(r"(?<![\s,;&])[\s,;&]+[\"']?[\w.-]{1,40}[\"']?=(?=[^\s=])")      # another `name=value` ends a value of several words
# what stands in place of a value and is none. Only as the whole value: the start of a longer one is a secret.
_PLAIN = re.compile(
    r"(?:none|null|nil|true|false|yes|no|on|off|ok|(?:is |was |not |already |now )*(?:set|unset|given|asked|needed|found|stored|saved|known"
    r"|changed|unchanged|removed|empty|missing|required|optional|wrong|invalid|incorrect|rejected|refused|accepted|expired|unknown|present"
    r"|absent|configured|encrypted|hidden|redacted|read|spent)|n/a|-+|\*+|\.\.\.|\((?:none|not set|unset|empty)\)"
    # the Hub's own sentences that go on after such a word
    r"|keep\s+the\s+password\s+safe\s+to\s+restore\s+it|delete\s+it\s+once\s+the\s+reader\s+is\s+flashed"
    r"|wrong\s+password,\s+or\s+the\s+file\s+is\s+damaged\.\s+nothing\s+was\s+changed)"
    r"[.!)]*(?=[ \t\r]*(?:\n|\Z|[,;]|[)}\]]|[ \t][\w.-]+=))")
# After an option, after `bearer`, and after `: ` for a value of one word: the first word of a sentence, no value.
_PROSE = frozenset("a add an and are as asks at auth authentication authorization by can cannot could credential credentials did do does "
                   "error expecting expired for from had handlers has header headers if in incorrect invalid is it its let make may missing must "
                   "needs no not of on or paste required run scheme set signature stays sudo that the then they this to token tokens type "
                   "unable unsupported use was what when which will with without wrong you".split())

_STAMP = re.compile(r"(?:\d{4}-\d\d-\d\dT[\d:.,]+(?:[+-]\d\d:?\d\d|Z)? \S+ [^\s:\[]+(?:\[\d+\])?: ?)?")      # what journalctl puts before a line
_RECORD = re.compile(r"(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\b|==> |Traceback ")      # a new message begins, so a value has ended

_BLANKS = re.compile(r"[ \t]*")       # what a line is indented with
_ODD_BLANK = re.compile(r"[^\S \t\r\n]")        # every other blank inside a line, such as a no-break space
_SMALL = re.compile(r"[a-z]{1,16}(?![\w-])")       # a plain word

KEY_LINES = 200         # how many lines a private key may have
_KEY_BEGIN = re.compile(r"-{4,5} ?BEGIN (?:[A-Z0-9]{1,12} ){0,4}PRIVATE KEY(?: BLOCK)? ?-{4,5}")      # a private key begins
_KEY_END = re.compile(r"-{4,5} ?END (?:[A-Z0-9]{1,12} ){0,4}PRIVATE KEY(?: BLOCK)? ?-{4,5}")          # and ends
# a line of it. The look ahead lets the first blanks and quotes be taken in one way only, also when nothing stands behind them
_KEY_LINE = re.compile(r"[\s\"'|>#*]*(?![\s\"'|>#*])(?:[A-Za-z0-9+/=]*|(?:Proc-Type|DEK-Info|Version|Comment|Hash): ?[^\n]*)(?:\\[nr])*[\s\"',\\]*")

_STRICT_USER = re.compile(r"://[^\s/?#\"'<>,;|()]*@")       # user and password of a well-formed address
_AT_WORD = re.compile(r"(?<!\S)[^\s@]*@\S*")                # a word that holds an `@`
_NEXT_ADDRESS = re.compile(r"(?<=[,;|\"'<>()])[A-Za-z][\w+.-]*://")      # a second address in the same word
_OPENING = re.compile(r"[\"'(<\[{]*")                       # the signs before a word
_MAIL_LINK = re.compile(r"[\"'(<\[{]*mailto:[^\s:@/]+@[^\s:@/]+", re.I)      # holds no password
_HOST = re.compile(r"[\w.:-]*")                             # a host with its port
_OTHER_AT = re.compile(r"&(?:#0*64|#x0*40|commat);|[\uff20\ufe6b]", re.I)       # other ways to write `@`
_AT = re.compile("@")                                       # what a line with a user in it holds
_NO_SCHEME = re.compile(r"//(?<![^\s\"'(<=,]//)[^\s/@\"'<>]*@")      # the user of an address that begins with `//`
# `name:password` at the place of a host, where the `@` is missing: the text was cut, or a blank stands in the password. A port or
# its placeholder is none.
_CUT_ADDRESS = re.compile(
    r"(://[^\s/:@?#\"'<>\[\]]*:)"
    r"(?![:/]|\{[\w.]*\}|\$\{?\w*port\b|%[sd]\b|port\b|\d{1,5}(?:$|[\s/?#,;)\]}\"'<>|&\\`*]|->?|[.:!\u2026]+(?:$|[\s\"')])))"
    r"[^\s\"'<>]+(?:(?: [^\s\"'<>@:/]*){1,3}@)?", re.I | re.M)
_COLON, _SLASH = r"%(?:25)*3A", r"(?:/|%(?:25)*2F)"         # the signs of an address inside another address
# the user and password of such an address
_CODED_USER = re.compile(rf"({_COLON}{_SLASH}{{2}})(?:(?!{_COLON}{_SLASH}{{2}})[^\s&\"'<>])*%(?:25)*40", re.I)
# the same where the `@` is missing
_CODED_CUT = re.compile(rf"({_COLON}{_SLASH}{{2}}[^\s%/&\"'<>]*{_COLON})(?!{_SLASH}|port\b|\d{{1,5}}(?!\w))[^\s&\"'<>]+", re.I)


def secrets(s: str) -> str:
    """`s` without passwords, tokens, codes and private keys, and without the user and password of an address. Hosts,
    addresses, serials and names stay. Give it whole lines, and of a part of a log SPAN lines more at its start: a value is
    known by what stands before it."""
    return without_user(without_values(s))


def without_values(s: str) -> str:
    """`secrets`, but with the user and password left in an address that is not well formed."""
    if "PRIVATE KEY" in s:
        s = _without_private_keys(s)
    if "@" in s:
        s = _STRICT_USER.sub("://", s)
    if any(start in s for start in _KEY_STARTS):
        s = _KEYS.sub(HIDDEN, s)
    # The wide reading is a second one, so that it can only hide more: what it takes for the value of a name further up can hold
    # a name with a value of its own. Before it the user of each address goes as `without_user` takes it, so that a value it
    # hides cannot end inside an address and leave its password behind. It is left out when it can find nothing more: no odd
    # blank, no address changed, and no value looked for further below than the first reading looks.
    first = _Values(s)
    s = read = first.hidden()
    if "@" in s:
        s = in_lines(s, _AT, lambda line: _AT_WORD.sub(lambda m: _without_scheme_user(m.group(0)), line))
    if first.deeper or s != read or _has_odd_blank(s):
        s = _Values(s, wide=True).hidden()
    return _without_a_cut_key(s) if "PRIVATE KEY" in s else s


def _has_odd_blank(s: str) -> bool:
    """Whether `s` holds a blank of `_ODD_BLANK`. In a text of plain letters looking for each of the few is much faster."""
    return any(c in s for c in "\x0b\x0c\x1c\x1d\x1e\x1f") or (not s.isascii() and bool(_ODD_BLANK.search(s)))


def in_lines(text: str, mark: re.Pattern, change) -> str:
    """`text` with `change` made to each line in which `mark` is found. Most lines of a log have none, and looking for a mark that
    begins with a fixed sign is much faster than the pattern itself. `change` must not need the line before or after."""
    out, done = [], 0
    for m in mark.finditer(text):
        if m.start() < done:
            continue
        start = max(done, text.rfind("\n", done, m.start()) + 1)
        end = text.find("\n", m.start())
        end = len(text) if end < 0 else end
        out += [text[done:start], change(text[start:end])]
        done = end
    return "".join(out) + text[done:] if out else text


# ---------- the user and password of an address ----------

def without_user(text: str, *, host_too: bool = False) -> str:
    """`text` with the user and password taken out of every address in it, up to the last `@` of the word, because a password
    may hold `@`, `:` or `/`. The host and the rest stay; `host_too` hides the host of an address without a scheme. Where the
    `@` is missing, what stands in the place of a password goes, with the rest of the word."""
    if "&" in text or not text.isascii():
        text = _OTHER_AT.sub("@", text)
    if "@" in text:
        text = in_lines(text, _AT, lambda line: _NO_SCHEME.sub("//", _AT_WORD.sub(lambda m: _word_without_user(m.group(0), host_too), line)))
    if "://" in text:
        text = _CUT_ADDRESS.sub(rf"\1{HIDDEN}", text)
    if "%" in text:
        text = _CODED_CUT.sub(rf"\1{HIDDEN}", _CODED_USER.sub(r"\1", text))
    return text


def _without_scheme_user(word: str) -> str:
    """`word` without the user and password of each address with a scheme in it."""
    starts = [0, *(m.start() for m in _NEXT_ADDRESS.finditer(word)), len(word)]
    parts = []
    for part in (word[a:b] for a, b in zip(starts, starts[1:])):
        scheme, at = part.find("://"), part.rfind("@")
        parts.append(part[:scheme + 3] + part[at + 1:] if 0 <= scheme < at else part)
    return "".join(parts)


def _word_without_user(word: str, host_too: bool) -> str:
    word = _without_scheme_user(word)
    at = word.rfind("@")        # the same without a scheme: `user:password@host`
    if not 0 <= word.find(":") < at or _MAIL_LINK.fullmatch(word):
        return word
    opening = _OPENING.match(word).group(0)
    return opening + HIDDEN + word[_HOST.match(word, at + 1).end():] if host_too else opening + word[at + 1:]


# ---------- private keys ----------

def _message(line: str) -> int:
    """Where the text of a line begins, after what the journal puts before it."""
    return _STAMP.match(line).end()


def _without_private_keys(s: str) -> str:
    """`s` without the blocks of private keys. Other lines that were logged in between stay. Lines at the start of `s` that
    end in the end of a key belong to it: its start was cut off."""
    out: list[str] = []
    left = 0                    # how many lines the key may still go on; 0 outside of a key
    leading: list[int] | None = []      # the lines so far that can be the middle of a key
    for line in s.split("\n"):
        at = _message(line)
        if left or leading is not None:
            end = _KEY_END.search(line)
            if end and not _KEY_BEGIN.search(line, 0, end.start()):
                for i in leading or ():
                    out[i] = out[i][:_message(out[i])] + HIDDEN
                if leading:         # they are hidden: the next end does not go over them again
                    leading = []
                line, left = line[:at] + HIDDEN + line[end.end():], 0
            elif _KEY_LINE.fullmatch(line, at):
                if left and line[at:].strip():
                    line = line[:at] + HIDDEN
                elif leading is not None and line[at:].strip():
                    leading.append(len(out))
            elif not line.startswith("-- "):        # journalctl's own line about the start of the log
                leading = None
            left = max(0, left - 1)
        if "PRIVATE KEY" in line:
            line, opened = _key_in_line(line)
            left, leading = (KEY_LINES if opened else left), None
        out.append(line)
    return "\n".join(out)


def _without_a_cut_key(s: str) -> str:
    """`s` without the rest of a private key whose start was cut off, also with other messages between its lines: what can be
    a line of a key goes, from the start of `s` to the first end of a key, when that comes within KEY_LINES lines. It is a step
    of its own after the others, so it only hides more than they do."""
    end = _KEY_END.search(s)
    if not end or _KEY_BEGIN.search(s, 0, end.start()) or s.count("\n", 0, end.start()) >= KEY_LINES:
        return s
    lines = s[:end.start()].split("\n")
    for i, line in enumerate(lines[:-1]):
        at = _message(line)
        if line[at:].strip() and _KEY_LINE.fullmatch(line, at):
            lines[i] = line[:at] + HIDDEN
    lines[-1] = lines[-1][:_message(lines[-1])]        # its last line goes up to the end, as in a key whose start is seen
    return "\n".join(lines) + HIDDEN + s[end.end():]


def _key_in_line(line: str) -> tuple[str, bool]:
    """(the line without the keys in it, whether the last of them goes on in the next line)."""
    parts, at = [], 0
    while begin := _KEY_BEGIN.search(line, at):
        parts += [line[at:begin.start()], HIDDEN]
        end = _KEY_END.search(line, begin.end())
        if not end:
            return "".join(parts), True
        at = end.end()
    return "".join(parts) + line[at:], False


# ---------- values that follow a name ----------

def _is_advice(line: str) -> bool:
    """The Hub's own advice below an error: the whole line is `Fix: ` and one of its fixed sentences. No other line below a
    value is known to be no part of it."""
    line = line.rstrip(" \t\r")
    return line.startswith("Fix: ") and line[5:] in ADVICE


class _Values:
    """One reading of a text, from its start to its end, that hides what follows a name of `_NAME`."""

    def __init__(self, s: str, wide: bool = False):
        self.s = s                          # the text as it is
        self.low = s.lower()                # the same in small letters, at the same places
        if len(self.low) != len(s):         # a few letters become two when they are made small
            self.low = s.translate({c: c + 32 for c in range(65, 91)})
        self.lines_below = SPAN if wide else 3      # how many lines below a name its value is looked for
        if wide:                            # every blank counts as one, such as a no-break space
            self.low = _ODD_BLANK.sub(" ", self.low)
        self.out: list[str] = []            # the result up to `done`
        self.done = 0                       # up to here the text is in `out`
        self.line = (0, -1)                 # (a place, the end of its line): the line last asked for
        self.deeper = False                 # a value was looked for further below than `lines_below`

    def hidden(self) -> str:
        """The text without the values."""
        low, at = self.low, 0
        places = {hint: found for hint in _HINTS if (found := low.find(hint)) >= 0}     # where each hint comes next
        while places:
            near = min(places.values())
            if near < at:
                for hint in [h for h, place in places.items() if place < at]:
                    places[hint] = low.find(hint, at)
                    if places[hint] < 0:
                        del places[hint]
                continue
            # the line of the hint, or what is left of it
            at = max(at, low.rfind("\n", at, near) + 1)
            end = self._eol(at)
            while at < end and (m := _NAME.search(low, at, end)):
                at = max(self._after(m), m.end())
                if at > end:
                    break
            else:
                at = end + 1
        return "".join(self.out) + self.s[self.done:]

    def _eol(self, at: int) -> int:
        """The end of the line `at` is in. It is remembered, so that a long line with many names is searched once."""
        if not self.line[0] <= at <= self.line[1]:
            found = self.s.find("\n", at)
            self.line = (at, found if found >= 0 else len(self.s))
        return self.line[1]

    def _hide(self, start: int, end: int) -> int:
        """Hide the text from `start` to `end`, without the blanks at its end; what is hidden already stays as it is."""
        while end > start and self.s[end - 1] in " \t\r":
            end -= 1
        if end > start and not self.s[start:end].isspace():     # a no-break space alone is no value: the value comes further on
            self.out += [self.s[self.done:start], HIDDEN]
            self.done = end
        return end

    def _after(self, m: re.Match) -> int:
        """Hide the value that belongs to the name `m`, if there is one, and say where to go on."""
        at = m.end()
        kind = next(k for k in ("words", "word", "code", "auth", "cookie", "bearer", "query") if m[k] is not None)
        before = self.low[max(0, m.start() - _LOOK):m.start()]
        option = bool(_OPTION.search(before))
        if m["end"] is not None:            # the sign stands on a line of its own
            below = self._text_below(at)
            sign = _SIGN_BELOW.match(self.low, below) if below >= 0 else None
            return self._value(kind, sign.end()) if sign else at
        if m["gap"] is not None:
            quoted = kind == "words" and self.s[at] in "\"'"        # SQL: PASSWORD 'value'
            if not (option or quoted or kind == "bearer") or (option and self.s[at] == "-"):
                return at
            if not quoted and self._is_prose(at):
                return at
            kind = kind if quoted else "word"
        elif m["list"] is not None:
            if not option and kind not in ("auth", "cookie") and not before.endswith("x-"):
                return at
        elif m["tag"] is not None:          # XML: <password>value</password>
            if not _TAG.search(before):
                return at
            end = self.s.find("<", at, self._eol(at))
            return self._hide(at, end if end >= 0 else self._eol(at))
        elif option and kind == "words":
            kind = "word"
        elif kind in ("word", "code") and m["sign"] == ":" and m["quote"] is None and self.low[at - 1] == " " and self._is_prose(at):
            return at
        elif kind == "query" or _QUERY.search(before):
            return self._hide(at, _FIELD.match(self.s, at).end())
        return self._value(kind, at, named_in_quotes=m["quote"] is not None and m["sign"] is not None)

    def _is_prose(self, at: int) -> bool:
        word = _SMALL.match(self.low, at)
        return bool(word) and word.group(0) in _PROSE

    def _value(self, kind: str, at: int, named_in_quotes: bool = False) -> int:
        """Hide the value that begins at `at`, or on the next line when this one has ended."""
        named_at = at
        at = self._past_returns(at)
        if at >= self._eol(at):
            at = self._next_line(at)
            if at < 0:
                return -1
        if kind == "auth" and (scheme := _SCHEME.match(self.low, at)):
            at = scheme.end()
        elif kind == "auth" and _SCHEME_ALONE.fullmatch(self.low, at, self._eol(at)):
            at = self._next_line(at)
            if at < 0:
                return -1
        if self.s.startswith(HIDDEN, at):
            return at + len(HIDDEN)
        if opening := _OPEN.match(self.s, at):
            return self._quoted(opening.end(), opening.group(1))
        if plain := _PLAIN.match(self.low, at, at + _LOOK):
            return plain.end()
        if kind == "cookie" or (kind == "auth" and self.low.startswith("digest", at)) or (named_in_quotes and self.s[at] in "[{("):
            return self._hide(at, self._eol(at))
        if named_in_quotes:
            return self._hide(at, _ITEM.match(self.s, at).end())
        if kind == "words":
            return self._several_words(at, named_at)
        typed = _CODE.match(self.s, at).end() if kind == "code" else at
        return self._hide(at, typed if typed > at else _WORD.match(self.s, at).end())

    def _several_words(self, at: int, named_at: int) -> int:
        """A value without quotes goes on to the end of the line or to another `name=value`. It goes on in the next line after a
        `\\` at the end, and in lines that are indented more than the line with its name. Of those only the Hub's own advice
        stays, without the values in it; the lines below it can be the value again."""
        eol = self._eol(at)
        other = _OTHER.search(self.low, at, eol)
        if other:
            return self._hide(at, other.start())
        indent = self._indent(self.s.rfind("\n", 0, named_at) + 1)
        more = self.s[at:eol].rstrip().endswith("\\")
        self._hide(at, eol)
        for _ in range(SPAN):
            begin = self._text_of_line(eol + 1)
            if begin < 0 or not (more or self._indent(eol + 1) > indent):
                break
            eol = self._eol(begin)
            advice = not more and _is_advice(self.s[begin:eol])
            more = self.s[begin:eol].rstrip().endswith("\\")
            if advice:
                self.out += [self.s[self.done:begin], _Values(self.s[begin:eol]).hidden()]
                self.done = eol
            else:
                self._hide(begin, eol)
        return eol

    def _quoted(self, at: int, quote: str) -> int:
        """Hide up to the quote that ends the value, which can be some lines further on."""
        for _ in range(SPAN):
            eol = self._eol(at)
            end = self.s.find(quote, at, eol)
            while end > at and self.s[end - 1] == "\\":     # a quote inside the value
                end = self.s.find(quote, end + 1, eol)
            if end >= 0:
                if end > at:
                    self._hide(at, end)
                return end + len(quote)
            self._hide(at, eol)
            at = self._text_of_line(eol + 1)
            if at < 0:
                return eol
        return at

    def _indent(self, start: int) -> int:
        """How many blanks the text of the line at `start` begins with; -1 for an empty line."""
        begin = _STAMP.match(self.s, start).end()
        text = _BLANKS.match(self.low, begin).end()
        return text - begin if text < len(self.s) and self.s[text] not in "\r\n" else -1

    def _text_of_line(self, start: int) -> int:
        """Where the text of the line at `start` begins; -1 when there is none or when it begins a new message."""
        if start >= len(self.s):
            return -1
        begin = _BLANKS.match(self.low, _STAMP.match(self.s, start).end()).end()
        return -1 if _RECORD.match(self.s, begin) else begin

    def _past_returns(self, at: int) -> int:
        """The first place from `at` that is no carriage return."""
        while self.s.startswith("\r", at):
            at += 1
        return at

    def _next_line(self, at: int) -> int:
        """Where the value begins that a name at the end of a line announces, also after empty lines; -1 when a new
        message or another name stands there."""
        at = self._text_below(at)
        other = _NAME.search(self.low, at, min(at + _LOOK, self._eol(at))) if at >= 0 else None
        return -1 if other and other["end"] is None else at

    def _text_below(self, at: int) -> int:
        """Where the next text below the line of `at` begins, at most `lines_below` further on; -1 when there is none."""
        for _ in range(self.lines_below):
            at = self._text_of_line(self._eol(at) + 1)
            if at < 0:
                return -1
            at = self._past_returns(at)
            if at < self._eol(at):
                return at
        self.deeper = True
        return -1
