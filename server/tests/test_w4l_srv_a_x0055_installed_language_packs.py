"""RTA-X0055 (Hub half): on an installed Hub the program runs from a wheel, where the source checkout's strings/ folder
is not there. The language packs are then read from the program folder's resources (`<opt>/resources/strings`), which
install.sh fills from the release; a source checkout and FK_STRINGS_DIR work as before."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden import languages

REPO = Path(__file__).resolve().parents[2]    # the repository root (a source checkout)
STRINGS = REPO / "strings"                     # the checkout's language packs
INSTALL_SH = REPO / "install" / "install.sh"   # the installer whose language-pack step is run below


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


def _strings_step() -> str:
    """install.sh's language-pack step, as it is in the file: from its comment to the closing `fi`."""
    lines = INSTALL_SH.read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("# The language packs"))
    end = next(i for i in range(start, len(lines)) if lines[i] == "fi")
    return "\n".join(lines[start:end + 1]) + "\n"


def _run_step(tmp_path: Path, here: Path, res: Path) -> Path:
    opt = tmp_path / "opt"
    script = tmp_path / "step.sh"
    script.write_text(f'set -eu\nHERE="{here}"\nRES="{res}"\nOPT="{opt}"\n' + _strings_step(), encoding="utf-8")
    subprocess.run(["bash", str(script)], check=True, timeout=30)
    return opt / "resources" / "strings"


# the skip for the tests that run install.sh's step: they need bash and coreutils `install`, as the Linux installer does
posix_only = pytest.mark.skipif(os.name != "posix" or shutil.which("bash") is None or shutil.which("install") is None,
                                reason="runs install.sh's step with bash and coreutils install (Linux installer)")


@posix_only
def test_x0055_a_release_installs_the_packs_it_carries(tmp_path):
    release = tmp_path / "release"
    _packs(release / "install" / "strings")
    got = _run_step(tmp_path, release, release / "install")
    assert sorted(p.name for p in got.iterdir()) == ["de.json", "en.json", "languages.xml", "ru.json"]


@posix_only
def test_x0055_a_release_without_packs_does_not_look_above_itself(tmp_path):
    release = tmp_path / "unpacked" / "release"
    (release / "install").mkdir(parents=True)
    _packs(tmp_path / "unpacked" / "strings")          # a folder that happens to sit above the unpacked release
    got = _run_step(tmp_path, release, release / "install")
    assert not got.exists()


@posix_only
def test_x0055_a_source_checkout_installs_its_top_level_packs(tmp_path):
    checkout = tmp_path / "checkout"
    _packs(checkout / "strings")
    (checkout / "install").mkdir()
    got = _run_step(tmp_path, checkout / "install", checkout / "install")
    assert (got / "languages.xml").is_file() and (got / "de.json").is_file()
