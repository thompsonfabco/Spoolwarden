"""RTA-X0329: every command the Enterprise guide lists as working without the database is one the command line has."""
from __future__ import annotations

import re
from itertools import product
from pathlib import Path

from spoolwarden import cli

DOCS = Path(__file__).resolve().parents[2] / "docs"     # the documents shipped with the repository


def _parses(words: list[str]) -> bool:
    ap, _sub, _handlers = cli._build_parser()
    try:
        ap.parse_args([*words, "-h"])
    except SystemExit as e:
        return e.code in (0, None)
    return True


def test_x0329_the_commands_that_work_without_the_database_exist(capsys):
    text = (DOCS / "enterprise.md").read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("- **Works without the database:**"))
    commands = re.findall(r"`([^`]+)`", line)
    assert commands == [
        "break-glass clear", "setup-code [--new] [--revoke-trusted]", "enterprise setup-code-fallback off",
        "enterprise key-mode", "enterprise key-export", "enterprise db status|start|restore|upgrade",
    ]
    unknown = []
    for cmd in commands:
        parts = [w.split("|") for w in re.sub(r"\[[^\]]*\]", "", cmd).split() if w != "..."]
        for words in product(*parts):
            if not (_parses(list(words)) or _parses(["enterprise", *words])):
                unknown.append(" ".join(words))
    capsys.readouterr()
    assert unknown == []
