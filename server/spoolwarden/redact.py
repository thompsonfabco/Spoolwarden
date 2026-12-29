"""Taking the owner's addresses and serials out of text the setup console shows without the setup code (the Overview's
rows, a job's log), and the secrets out of every log that is shown (`secrets`, the shapes in secret_text.py). For the
addresses there are two nets: the values this server knows (its printers' serials, IPs and hosts, the station's address,
the public URL), then the shapes of what it may not know about (URLs, which covers fkit://pair links, IP addresses,
local names, serial-like words, account ids). Shapes, not one owner's value: this ships to every owner, and what must
never be written anywhere can't be listed here.
A line that loses too much only reads worse; a line that keeps too much is the failure, so it errs towards hiding.
No pattern here may start again inside what another start has read already (the look back at the start of each), because
a log can hold one line of some megabytes.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .secret_text import HIDDEN, SPAN, in_lines, secrets, without_user, without_values

__all__ = ["HIDDEN", "SPAN", "known_values", "secrets", "text", "without_user"]

# Each `..._MARK` is in every line that the pattern after it can match, and is much faster to look for.
_URL_MARK = re.compile("://")
# a whole address with its scheme
_URL = re.compile(r"(?<![a-z0-9+.-])[a-z0-9+.-]+://[^\s\"'<>)]+", re.I)
# the last three numbers of an IPv4 address
_IPV4_MARK = re.compile(r"\.\d{1,3}\.\d{1,3}\.\d")
# an IPv4 address, also with a port or a network size
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?(?::\d{1,5})?(?![\d.])")
# at least a "::", or six groups: a time such as 14:03:22 or a MAC-less "a:b" is left alone
_IPV6_MARK = re.compile(r":(?::|(?:[0-9a-f]{1,4}:){4})", re.I)       # what `_ipv6` hides has one of these
_IPV6 = re.compile(r"(?<![\w:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![\w:])", re.I)        # one run of hex groups that `_ipv6` judges
# the end of a local name
_LOCAL_MARK = re.compile(r"\.(?:local|lan|home|internal|arpa|example)", re.I)
# a local name up to its last such end, also with a port
_LOCAL = re.compile(r"(?<![a-z0-9._-])[._-]*[a-z0-9][a-z0-9._-]*\.(?:local|localdomain|lan|home|internal|arpa|example)\b"
                    r"(?::\d{1,5})?", re.I)
# a serial: 12-20 capitals and digits with both in it (Bambu's look like this; a word of capitals or a date does not)
_SERIAL = re.compile(r"\b[0-9A-Z]{12,20}\b")
# a Bambu account id: Studio's user folder and the sync's query parameter name it; any long run of digits may be one
_ACCOUNT = re.compile(r"(\b[Uu](?:[Ss][Ee][Rr][_-]?)?[Ii][Dd]\b[=:\s\"']+)[^\s&\"']+")
# any other long number may be an account id too
_LONG_NUMBER = re.compile(r"\b\d{9,}\b")
# Studio's folder of one account
_USER_FOLDER = re.compile(r"([\\/]user[\\/]+)[^\\/\s]+", re.I)
# in every e-mail address
_EMAIL_MARK = re.compile("@")
# an e-mail address
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_UNIT_ENDS = (".service", ".timer", ".socket", ".path", ".mount", ".target")      # `name@instance.service` is a unit, no e-mail address


def _ipv6(m: re.Match) -> str:
    s = m.group(0)
    return HIDDEN if "::" in s or s.count(":") >= 5 else s


def _email(m: re.Match) -> str:
    return m.group(0) if m.group(0).endswith(_UNIT_ENDS) else HIDDEN


def _serial(m: re.Match) -> str:
    """A word of capitals alone, or a number alone, is no serial."""
    return m.group(0) if m.group(0).isalpha() or m.group(0).isdigit() else HIDDEN


def known_values(cfg: dict | None = None) -> list[str]:
    """What this server knows that must not show: its printers' serials, IPs and hosts, its station and public
    addresses. Longest first, so a value inside another goes with it. Never raises: a registry or config that cannot
    be read leaves the shapes to do the work."""
    out: set[str] = set()
    try:
        from .bridge import registry
        for p in registry.load().values():
            out.update(str(v) for v in (p.serial, p.ip, getattr(p, "host", "")) if v)
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import config
        c = cfg if cfg is not None else config.load()
        for url in ((c.get("web") or {}).get("public_url"), (c.get("station") or {}).get("url"), c.get("spoolman_url")):
            host = urlsplit(url).hostname if isinstance(url, str) else None
            if host and host not in ("localhost",):
                out.add(host)
        out.update(str(a) for a in (c.get("station") or {}).get("allow") or () if a)
    except Exception:  # noqa: BLE001
        pass
    return sorted((v for v in out if len(v) >= 4 and v not in ("127.0.0.1", "localhost")), key=len, reverse=True)


def text(s: str, known: list[str] | None = None) -> str:
    """`s` without secrets, addresses or serials. Loopback stays hidden too: nothing here needs it, and a rule with no
    exceptions is one a test can hold. Give it whole lines: the patterns need the start of what they hide, so a slice that
    begins inside a value shows the rest of it."""
    s = without_user(without_values(s), host_too=True)
    s = in_lines(s, _URL_MARK, lambda line: _URL.sub(HIDDEN, line))
    s = in_lines(s, _EMAIL_MARK, lambda line: _EMAIL.sub(_email, line))
    s = _USER_FOLDER.sub(lambda m: m.group(1) + HIDDEN, s)
    s = _LONG_NUMBER.sub(HIDDEN, _ACCOUNT.sub(lambda m: m.group(1) + HIDDEN, s))
    for v in known if known is not None else known_values():
        s = s.replace(v, HIDDEN)
    s = in_lines(s, _IPV4_MARK, lambda line: _IPV4.sub(HIDDEN, line))
    s = in_lines(s, _IPV6_MARK, lambda line: _IPV6.sub(_ipv6, line))
    s = in_lines(s, _LOCAL_MARK, lambda line: _LOCAL.sub(HIDDEN, line))
    return _SERIAL.sub(_serial, s)
