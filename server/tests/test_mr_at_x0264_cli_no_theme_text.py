"""MR-AT-X0264: the catalogue text for an unknown theme names the themes the command accepts (RTA-X0264). The CLI prints
the same words from cmd_config.py as a literal; the catalogue text must not name a theme that does not exist."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]    # the repository root (strings/ and server/ are under it)
NAMED = re.compile(r"console, workbench, (\w+)")     # the third of the four named looks in a text


def test_the_catalogue_text_names_the_same_themes_as_the_command():
    source = (ROOT / "server" / "spoolwarden" / "cli" / "cmd_config.py").read_text(encoding="utf-8")
    third = NAMED.search(source).group(1)
    assert third == "palette"
    for lang in ("en", "de", "ru"):
        text = json.loads((ROOT / "strings" / f"{lang}.json").read_text(encoding="utf-8"))["cli_fix_no_theme"]
        assert NAMED.search(text).group(1) == third, f"{lang}: the text names {NAMED.search(text).group(1)!r}, which is not a theme"
