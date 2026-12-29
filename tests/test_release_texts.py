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


def test_the_0_9_0_release_notes_name_what_changes_without_being_asked():
    notes = _text("release-notes/v0.9.0.md")
    assert "A Linux Hub installed with Enterprise from the start (`--modules server,enterprise`) starts on PostgreSQL" in notes
    assert "there is no way back to files on that Hub" in notes
    assert "administrator address list also applies without multi-user login" in notes
    assert "importers stay until 0.10.0" in notes


def test_the_enterprise_guide_says_which_linux_hub_starts_on_postgresql():
    guide = _text("docs/enterprise.md")
    assert "**A Linux Hub installed with Enterprise from the start (`--modules server,enterprise`) starts on PostgreSQL**" in guide
    assert "**Until you convert it, an Enterprise Hub uses split storage.**" not in guide
