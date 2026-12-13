"""RTA-X0055 (Hub half): on an installed Hub the program runs from a wheel, where the source checkout's strings/ folder
is not there. The language packs are then read from the program folder's resources (`<opt>/resources/strings`), which
install.sh fills from the release; a source checkout and FK_STRINGS_DIR work as before."""
from __future__ import annotations

import shutil
from pathlib import Path

from spoolwarden import languages

REPO = Path(__file__).resolve().parents[2]
STRINGS = REPO / "strings"                     # the checkout's language packs
INSTALL_SH = REPO / "install" / "install.sh"


def _packs(dest: Path) -> None:
    dest.mkdir(parents=True)
    for name in ("languages.xml", "en.json", "de.json", "ru.json"):
        shutil.copy(STRINGS / name, dest / name)


def test_x0055_an_installed_hub_reads_the_packs_from_its_resources(tmp_path, monkeypatch):
    monkeypatch.delenv("FK_STRINGS_DIR", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_STRINGS_DIR", raising=False)
    monkeypatch.setattr(languages, "_SOURCE_STRINGS", tmp_path / "site-packages" / "strings")   # a wheel: no such folder
    monkeypatch.setenv("FK_OPT", str(tmp_path / "opt"))
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    _packs(tmp_path / "opt" / "resources" / "strings")
    codes = {e["code"] for e in languages.catalog()}
    assert {"de", "ru"} <= codes


def test_x0055_a_source_checkout_still_reads_its_own_folder(monkeypatch):
    monkeypatch.delenv("FK_STRINGS_DIR", raising=False)
    monkeypatch.delenv("SPOOLWARDEN_STRINGS_DIR", raising=False)
    assert languages._strings_dir() == STRINGS.resolve()


def test_x0055_install_sh_puts_the_packs_in_the_resources():
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert '"$OPT/resources/strings"' in text
    assert "languages.xml" in text and "*.json" in text
