"""Wave 3 lane c04 text rows: RTA-X0177 (README verb), RTA-X0214 (Orca wait wording), RTA-X0369 (keytool on PATH)."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # repository root


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_readme_names_the_tag_reader_flash_verb():
    readme = _read("README.md")
    assert "tag-reader setup" not in readme
    assert "sudo spoolwarden tag-reader flash" in readme
    # the verb is real: cmd_reader registers flash under tag-reader (setup only under the old `reader` alias)
    assert 'flash_name = "setup" if alias else "flash"' in _read("server/spoolwarden/cli/cmd_reader.py")


def test_docs_say_orca_only_blocks_when_the_hub_makes_orca_presets():
    guide = _read("docs/user-guide.md")
    assert "while Bambu Studio or Orca Slicer is open" not in guide
    assert "only while the Hub makes Orca Slicer presets" in guide
    pair = _read("pc-sync/sw_sync/__main__.py")
    assert "waits while Bambu Studio (or Orca Slicer) is open" not in pair


def test_keystore_script_resolves_keytool_on_path():
    text = _read("tools/android_keystore.ps1")
    assert re.search(r"Get-Command 'keytool' -CommandType Application -ErrorAction SilentlyContinue", text)
    assert "$keytool = $onPath.Source" in text
    assert "\r" not in text
