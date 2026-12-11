"""MR-AT-X0373: the Enterprise Toggles "Save" button and the user dialog's confirm button show a word, not the raw key
common_save (RTA-X0373). Source check: every catalogue key the Enterprise scripts ask for by a literal name is in
strings/en.json (a key that is built at run time, like "ent_tab_" + name, is not a literal and is not looked at here)."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]    # the repository root (strings/ and server/ are under it)
CATALOGUE = json.loads((ROOT / "strings" / "en.json").read_text(encoding="utf-8"))    # the English catalogue
STATIC = ROOT / "server" / "spoolwarden" / "setup_static"    # the setup page scripts
ASKS = re.compile(r'\b(?:SW\.t|t)\(\s*"([a-z][a-z0-9_]*[a-z0-9])"')    # a literal key; one ending in "_" is the start of a built key


def test_the_enterprise_scripts_ask_only_for_keys_the_catalogue_holds():
    missing = {}
    for path in sorted(STATIC.glob("setup_enterprise*.js")):
        for key in ASKS.findall(path.read_text(encoding="utf-8")):
            if key not in CATALOGUE:
                missing.setdefault(path.name, set()).add(key)
    assert not missing, f"keys that are not in strings/en.json: {missing}"


def test_the_save_word_is_in_every_language():
    for lang in ("en", "de", "ru"):
        pack = json.loads((ROOT / "strings" / f"{lang}.json").read_text(encoding="utf-8"))
        assert pack["common_save"].strip()
