"""A file of the program as an old release tag holds it, for the tests that run the old release's code."""
from __future__ import annotations

import shutil
import subprocess

import pytest

OLD_PACKAGE = "server/filament_kit"     # the package's folder in the tags up to the rename


def old_file(tag: str, name: str, where: list[str]) -> bytes:
    """`name` of the package in `tag`, from the repository `where` names (git's own options). Skips only when git or
    the tag is not there; a tag that is there and does not hold the file fails."""
    git = shutil.which("git")
    if not git:
        pytest.skip("no git")

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([git, "-c", "safe.directory=*", *where, *args], capture_output=True, timeout=30)

    if run("rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}").returncode:
        pytest.skip(f"the tag {tag} is not in this clone")
    got = run("show", f"{tag}:{OLD_PACKAGE}/{name}")
    assert got.returncode == 0, got.stderr.decode(errors="replace")
    return got.stdout
