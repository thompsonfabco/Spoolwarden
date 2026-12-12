"""RTA-X0247: every `spoolwarden config set <key>` in the documents names a key the command takes."""
from __future__ import annotations

import re
from pathlib import Path

from spoolwarden.cli import cmd_config

DOCS = Path(__file__).resolve().parents[2] / "docs"     # the documents shipped with the repository


def test_x0247_every_documented_config_set_key_is_one_the_command_takes():
    keys = set(cmd_config._set_keys())
    found = []
    for doc in sorted(DOCS.rglob("*.md")):
        for key in re.findall(r"spoolwarden config set ([A-Za-z_][A-Za-z0-9_.]*)", doc.read_text(encoding="utf-8")):
            found.append((doc.name, key))
    assert found, "no `config set` in the documents: the test reads the wrong place"
    assert [(d, k) for d, k in found if k not in keys] == []
