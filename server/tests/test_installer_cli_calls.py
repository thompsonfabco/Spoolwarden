"""The commands the installer scripts call exist in the CLI, and the wrapper sends each root command to root (F-01, F-02).

Both classes are read off the real sources (the scripts and the command specs), so a new call or a new root command
that nothing registers or routes fails here without a container.
"""
import os
import re
from pathlib import Path

import pytest

from spoolwarden import cli
from test_cli_wrapper_routing import BASH, _route

ROOT = Path(__file__).resolve().parents[2]   # repository root, used to find the installer scripts
SCRIPTS = tuple(sorted((ROOT / "install").glob("*.sh"))) + (ROOT / "get.sh",)  # every installer script that may call the CLI
SWITCH = r'(?:(?:--plain|--no-progress|--json|--quiet|-q|--color=\S+)[ 	]+)*'  # the switches every command takes, before the command
PROGRAM = r'(?:"\$HUB_CLI"|"\$[A-Z_]+/bin/(?!python|pip)[a-z-]+"|/usr/local/bin/[a-z-]+)'  # the installed CLI, however a script names it
CALL = re.compile(PROGRAM + r'"?[ 	]+' + SWITCH + r'((?:[a-z][a-z-]*[ 	]*)+)')  # one CLI call: the words after the program and its switches
# Root commands the wrapper lets the service user start on purpose: the command takes root itself where it needs it.
USER_BY_DESIGN: dict[tuple[str, ...], str] = {}  # command path -> why the wrapper runs it as the user


def _paths() -> set[tuple[str, ...]]:
    return {tuple(s.path) for s in cli._all_specs()}


def _calls() -> list[tuple[str, tuple[str, ...]]]:
    out = []
    for script in SCRIPTS:
        if not script.is_file():
            continue
        for line in script.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#"):
                continue
            for m in CALL.finditer(line):
                out.append((f"{script.name}: {line.strip()[:90]}", tuple(m.group(1).split())))
    return out


def test_the_scripts_call_the_cli_at_all():
    """A pattern that matches nothing would let every call through: each script known to call the CLI must show calls."""
    seen = {where.split(":")[0] for where, _ in _calls()}
    assert {"install.sh", "uninstall.sh"} <= seen
    assert any(words[:1] == ("update-migrate",) for _, words in _calls())
    assert CALL.search('"$HUB_CLI" --plain update-migrate run') and CALL.search('"$X_VENV/bin/tool" modules units')


@pytest.mark.parametrize("where,words", _calls(), ids=lambda v: v if isinstance(v, str) else None)
def test_every_command_an_installer_script_calls_is_registered(where, words):
    known = _paths()  # the paths the parser is built from
    # the longest leading run of words that is a command; the rest are arguments
    found = [words[:n] for n in range(len(words), 0, -1) if words[:n] in known]
    assert found, f"{where}: the CLI has no command {' '.join(words)}"


def _root_paths() -> list[tuple[str, ...]]:
    return sorted({tuple(s.path) for s in cli._all_specs() if s.requires_root and tuple(s.path) not in USER_BY_DESIGN})


@pytest.mark.skipif(BASH is None or os.name == "nt", reason="the wrapper is a bash script for the Hub")
@pytest.mark.parametrize("path", _root_paths(), ids=" ".join)
def test_the_wrapper_runs_every_root_command_as_root(tmp_path, path):
    assert _route(tmp_path, list(path)).startswith("AS-ROOT "), f"{' '.join(path)} needs a root route in spoolwarden-cli.sh"
