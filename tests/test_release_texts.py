"""What the release notes and the user guide must keep saying, where a change of the program made older words wrong."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # repository root


def _text(path: str) -> str:
    return " ".join((ROOT / path).read_text(encoding="utf-8").split())


def test_the_guide_says_that_a_save_is_protected_in_postgresql():
    guide = _text("docs/user-guide.md")
    assert "so does every device while the Hub's data is in PostgreSQL" not in guide
    assert "While the Hub's data is in PostgreSQL, that address is protected too." in guide
