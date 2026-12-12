"""RTA-X0309: the user guide does not say backups are never encrypted: with a backup password set they are."""
from __future__ import annotations

from pathlib import Path

GUIDE = Path(__file__).resolve().parents[2] / "docs" / "user-guide.md"     # the user guide


def test_x0309_the_user_guide_names_the_backup_password_where_it_speaks_of_encryption():
    para = next(p for p in GUIDE.read_text(encoding="utf-8").split("\n\n") if "Keep the zip somewhere safe" in p)
    assert "The zip is not encrypted." not in para
    assert "backup password" in para
