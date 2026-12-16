"""RTA-X0329: every command the Enterprise guide lists as working without the database is one the command line has."""
from __future__ import annotations

import re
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
    paragraph = next(part for part in text.split("\n\n") if "Both commands work without PostgreSQL." in part)
    commands = re.findall(r"`sudo spoolwarden ([^`]+)`", paragraph)
    assert commands == ["enterprise break-glass clear", "enterprise setup-code-fallback off"]
    for command in commands:
        assert _parses(command.split()), command
    capsys.readouterr()
