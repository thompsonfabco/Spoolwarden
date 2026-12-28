"""Shared CLI formatting, prompts, error handling, and bounded timeouts."""
from __future__ import annotations

import datetime
import re
import sys
import time
from typing import Any

from .. import output, secret_input
from ..core.constants import Timeouts

KEY_FILE = "anthropic_key"
WEB_PASSPHRASE = "web_passphrase"
CLI_TOKEN = "cli_kit_token"

_SETUP_WORDS = {
    "server": "Hub",
    "station": "Weigh Station",
    "all-in-one": "Hub with Weigh Station",
    "custom": "Custom",
}
_SETUP_SENTENCE = {
    "server": "Hub",
    "station": "Weigh Station only",
    "all-in-one": "Hub with Weigh Station",
    "custom": "custom",
}

PAIR_POLL = 1.0
CONNECT_WAIT = Timeouts.HTTP_LONG - 10.0  # 20.0s for the CLI's connection to come up
REPORT_WAIT = Timeouts.HTTP_DEFAULT       # 10.0s for its first full report
CONNECT_POLL = 0.1
MANUAL_POLL = 1.0
SHARE_WAIT = Timeouts.SYSTEM_OP           # 60.0s


class GroupMissing(OSError):
    """A root-owned secret could not be given to the filament-kit group; nothing was changed."""


class _Ended(Exception):
    """End of input inside a menu session."""


class _Sentence(ValueError):
    """Error message shown as a sentence inside a menu session."""


class _Remove(Exception):
    """Signal to remove an optional secret in a menu."""


def _line(ok: bool, text: str, fix: str = "") -> bool:
    print(f"{'OK  ' if ok else 'FAIL'} {text}")
    if not ok and fix:
        print(f"     fix: {fix}")
    return ok


def _fmt_time(t: Any) -> str:
    if isinstance(t, str):
        return t
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "never"


def _iso(t: Any) -> str | None:
    """A time for ``--json``: ISO 8601 with offset; text kept as-is; no time is None."""
    if isinstance(t, str):
        return t
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not t:
        return None
    return datetime.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def _err_line(text: str) -> None:
    output.error(text)


def _input_ended() -> int:
    """The end of input at a secret prompt of a command: nothing was changed."""
    output.out("Input ended.")
    return 5


def _ask(prompt: str) -> str | None:
    with output.shown():
        print(prompt, end="", flush=True)
    line = sys.stdin.readline()
    if line == "":
        return None
    return line.rstrip("\r\n")


def _secret(prompt: str) -> str:
    """``secret_input.ask`` inside the menus: EOF ends the session."""
    try:
        return secret_input.ask(prompt)
    except EOFError:
        raise _Ended from None


def _ask_int(prompt: str, minimum: int) -> int | None:
    raw = _ask(prompt)
    if raw is None:
        return None
    try:
        n = int(raw.strip())
        if n < minimum:
            raise ValueError
        return n
    except ValueError:
        print(f"Please enter a number of at least {minimum}.")
        return None


def _ask_new_password(prompt: str = "New password: ") -> str | int:
    """Read a hidden password twice; returns the password string or a CLI exit code."""
    try:
        first = secret_input.ask(prompt)
        second = secret_input.ask("Confirm password: ")
    except EOFError:
        return _input_ended()
    if first != second:
        _err_line("the two passwords do not match.")
        return 1
    return first


def _cli_text(key: str) -> str:
    from . import context
    return context._hub_catalogue()[key]


def _plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def _lower_first(s: str) -> str:
    return s[:1].lower() + s[1:] if s else s


def _changes_word(n: int) -> str:
    return "1 change" if n == 1 else f"{n} changes"


def _titles(names) -> str:
    from .. import modules
    return ", ".join(modules.MODULES[n].title for n in names)


def _and_list(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _bare(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _attempt_failed(st: dict) -> str | None:
    """The last build attempt's error, unless it only waited for a PC sync (a normal state)."""
    from ..profiles import builds
    la = st.get("last_attempt") or {}
    if la.get("ok") is False and la.get("error") and not builds.is_waiting(la) and la["error"] != builds.WAIT_LIVE:
        return str(la["error"])
    return None


def _ask_choice(question: str, choices: tuple[str, ...], default: str, explain: dict[str, str]) -> str:
    """Ask a numbered choice question; returns the chosen key or raises _Ended on EOF."""
    print(question)
    for idx, key in enumerate(choices, 1):
        mark = " (default)" if key == default else ""
        print(f"  {idx}. {explain[key]}{mark}")
    while True:
        raw = _ask(f"Choose 1-{len(choices)} [default: {default}]: ")
        if raw is None:
            raise _Ended
        val = raw.strip().lower()
        if not val:
            return default
        if val in choices:
            return val
        if val.isdigit() and 1 <= int(val) <= len(choices):
            return choices[int(val) - 1]
        print(f"Please enter 1-{len(choices)}.")
