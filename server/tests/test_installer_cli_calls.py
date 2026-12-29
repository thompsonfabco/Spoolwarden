"""The commands the installer scripts call exist in the CLI, and the wrapper sends each root command to root (F-01, F-02).

Both classes are read off the real sources (the scripts and the command specs), so a new call or a new root command
that nothing registers or routes fails here without a container.
"""
import ast
import os
import re
import subprocess
import sys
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


def _owner_calls(text):
    """Read both named child calls and terminal exec argv from the embedded Python."""
    source = text.split("<<'PY_OWNER' || :\n", 1)[1].split("\nPY_OWNER\n", 1)[0]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "named":
            argv = node.args[1]
            assert isinstance(argv, ast.List), "unscanned named command"
            parts = argv.elts
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "argv" for t in node.targets):
            argv = node.value
            assert isinstance(argv, ast.List) and isinstance(argv.elts[0], ast.Name) and argv.elts[0].id == "cli"
            parts = argv.elts[1:]
        else:
            continue
        words = []
        for part in parts:
            if not isinstance(part, ast.Constant) or not isinstance(part.value, str) or part.value.startswith("-"):
                break
            words.append(part.value)
        assert words, f"unscanned installer command at owner line {node.lineno}"
        yield f"install.sh: owner line {node.lineno}", tuple(words)


def _calls() -> list[tuple[str, tuple[str, ...]]]:
    out = []
    for script in SCRIPTS:
        if not script.is_file():
            continue
        text = script.read_text(encoding="utf-8")
        if script.name == "install.sh":
            out.extend(_owner_calls(text))
        for line in text.splitlines():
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


def test_installer_owner_and_shell_calls_stay_visible():
    text = (ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    commands = sorted(words for _, words in _owner_calls(text))
    assert set(commands) <= _paths()
    assert commands == [
        ("enterprise", "key-import"), ("modules", "apply"), ("modules", "apply"), ("restore",), ("update-migrate", "run"),
    ]
    shell = {words for where, words in _calls() if where.startswith("install.sh:") and "owner line" not in where}
    assert {("backup", "create"), ("update-migrate", "recover"), ("update-migrate", "failing"),
            ("update-migrate", "finish"), ("library", "adopt"), ("datastore", "establish")} <= shell
    assert 'cli = "/usr/local/bin/spoolwarden"' in text
    assert 'hub = os.environ.get("SPOOLWARDEN_CLI") or cli' in text
    assert "subprocess.Popen([hub, *args]" in text
    assert "os.execv(cli, argv)" in text


@pytest.mark.skipif(not sys.platform.startswith("linux") or not BASH, reason="Linux installer owner and Bash")
@pytest.mark.parametrize("case", ["restore", "protected", "hosted", "keyed", "key-refused", "modules", "guided", "migration"])
def test_installer_request_order_and_exec_identity(tmp_path, case):
    """Keep real owner dispatch and rename sites with inert preparation, preflight and CLI."""
    text = (ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    prefix = text[:text.index("prepare_install() {")]
    prefix = prefix.replace("/etc/spoolwarden-authority", "$PWD").replace("ETC=/etc/filament-kit", "ETC=$PWD")
    prefix = prefix.replace('VENV="$OPT/venv"', 'VENV="$PWD/venv"')
    owner = text[text.index("# BEGIN INSTALLER OWNER"):text.index("# Earlier versions bundled")]
    assert owner.count('cli = "/usr/local/bin/spoolwarden"') == 1
    owner = owner.replace('cli = "/usr/local/bin/spoolwarden"', 'cli = "./record"')
    restore = text[text.index("# ---------- restore:"):text.index("# ---------- 4. install mode")]
    tail = text[text.rindex('if [ "$OLD_NAME" -eq 1 ]; then renamed_note; fi'):]
    record = tmp_path / "record"
    record.write_text(r"""#!/bin/bash
set -eu
printf 'exec %s\n' "$BASHPID"
printf 'arg <%s>\n' "$@"
printf 'guided <%s>\n' "${FK_GUIDED:-}"
printf '%s|%s\n' "$1 $2" "${SPOOLWARDEN_NO_FRESH_ACTIVATION:-}" >> fresh.log
""", encoding="utf-8")
    record.chmod(0o700)
    checker = tmp_path / "venv" / "bin" / "python"   # stands in for the --key-file check of the installed package
    checker.parent.mkdir(parents=True)
    checker.write_text(f"#!/bin/bash\nexit {int(case == 'key-refused')}\n", encoding="utf-8")
    checker.chmod(0o700)
    # Trace the existing request function before its real write and blocking acknowledgement.
    prefix = prefix.replace("request_phase() {", 'request_phase() {\n    printf \'request <%s>\\n\' "$@"')
    body = prefix + r"""
pf_check() { [[ $# == 1 && $1 == --after-install ]]; }
prepare_install() {
    for field in "${INSTALL_FIELDS[@]}"; do printf -v "$field" '%s' ""; done
    SELF_DIR=$PWD OLD_NAME=1 GUIDED=0 MIGRATE=0 HUB_CLI=./record
    MIGRATE_FLAGS=()
    case "$CASE" in
        restore) RESTORE="$PWD/old backup.zip" ;;
        protected) RESTORE="$PWD/old backup.enc" PASSWORD_FILE="$PWD/password file" ;;
        hosted) RESTORE="$PWD/old backup.zip" WITH_HOST_FILES=1 ;;
        keyed | key-refused) RESTORE="$PWD/old backup.zip" CUSTOM=enterprise KEY_FILE="$PWD/key file" ;;
        guided) GUIDED=1 ;;
        migration) MIGRATE=3; MIGRATE_FLAGS=(--import-anyway --repoint-printers) ;;
    esac
}
""" + owner + restore + tail
    assert "/usr/local/bin/spoolwarden" not in owner
    assert "AUTHORITY_DIR=$PWD" in prefix
    script = tmp_path / "installer with spaces.sh"
    script.write_text(body, encoding="utf-8")
    with subprocess.Popen([BASH, script.name], cwd=tmp_path, env={"CASE": case, "PATH": "/usr/bin:/bin"},
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
    if case == "key-refused":   # nothing is set up, imported or restored
        assert proc.returncode != 0 and "--key-file is not accepted" in stderr, (stdout, stderr)
        assert "this run sets nothing up and restores nothing" in stderr
        assert "request <enterprise>" not in stdout and "arg <" not in stdout
        return
    assert proc.returncode == 0 and not stderr, (stdout, stderr)
    notice = "filament-kit is now called Spoolwarden. The command is spoolwarden; filament-kit still works for now."
    lines = [line for line in stdout.splitlines() if line and not line.startswith("==> ")]
    assert lines[:2] == ["request <gate>", notice]
    assert lines.count(notice) == 1
    # a restore never activates a fresh database: neither the set-up apply before it, nor the restore's own run
    flags = [line.split("|") for line in (tmp_path / "fresh.log").read_text(encoding="utf-8").splitlines()]
    fresh = "1" if case in ("restore", "protected", "hosted", "keyed") else ""
    assert flags and all(flag == fresh for _, flag in flags), flags
    if case == "keyed":
        assert [words for words, _ in flags] == ["modules apply", "enterprise key-import", "restore --yes"]
    if case == "migration":
        children = [int(line.split()[1]) for line in lines if line.startswith("exec ")]
        assert len(children) == 3 and proc.pid not in children
        assert lines[2:] == [
            "request <switch>", "request <--import-anyway>", "request <--repoint-printers>",
            f"exec {children[0]}", "arg <update-migrate>", "arg <run>", "arg <--import-anyway>",
            "arg <--repoint-printers>", "guided <>", "request <apply>", f"exec {children[1]}",
            "arg <modules>", "arg <apply>", "guided <>", f"exec {children[2]}",
            "arg <update-migrate>", "arg <finish>", "guided <>", "request <finished>",
        ]
    elif case in ("restore", "protected", "hosted"):
        backup = str(tmp_path / ("old backup.enc" if case == "protected" else "old backup.zip"))
        password = [str(tmp_path / "password file")] if case == "protected" else []
        hosted = ["--with-host-files"] if case == "hosted" else []
        request = ["restore", backup, *password, *hosted]
        argv = ["restore", "--yes", *(["--password-file", *password] if password else []), *hosted, backup]
        assert lines[2:] == [*(f"request <{s}>" for s in request), f"exec {proc.pid}",
                             *(f"arg <{s}>" for s in argv), "guided <>"]
    elif case == "keyed":       # the key is imported after the set-up and before the restore
        asked = [line for line in lines[2:] if line.startswith(("request ", "arg "))]
        key, backup = str(tmp_path / "key file"), str(tmp_path / "old backup.zip")
        assert asked == [
            "request <enterprise>", "arg <modules>", "arg <apply>", "arg <--no-pair>",
            "request <key-import>", f"request <{key}>", "arg <enterprise>", "arg <key-import>", f"arg <{key}>",
            "request <restore>", f"request <{backup}>", "arg <restore>", "arg <--yes>", f"arg <{backup}>",
        ]
    else:
        guided = "1" if case == "guided" else ""
        assert lines[2:] == [f"request <{case}>", f"exec {proc.pid}", "arg <modules>", "arg <apply>",
                             f"guided <{guided}>"]


def _root_paths() -> list[tuple[str, ...]]:
    return sorted({tuple(s.path) for s in cli._all_specs() if s.requires_root and tuple(s.path) not in USER_BY_DESIGN})


@pytest.mark.skipif(BASH is None or os.name == "nt", reason="the wrapper is a bash script for the Hub")
@pytest.mark.parametrize("path", _root_paths(), ids=" ".join)
def test_the_wrapper_runs_every_root_command_as_root(tmp_path, path):
    assert _route(tmp_path, list(path)).startswith("AS-ROOT "), f"{' '.join(path)} needs a root route in spoolwarden-cli.sh"


@pytest.mark.skipif(not sys.platform.startswith("linux") or not BASH, reason="needs Bash and a Linux pseudo-terminal")
@pytest.mark.parametrize("args,terminal,error", [
    (["--modules", "server,enterprise", "--key-file", "key"], False, "--key-file requires --restore"),
    (["--restore", "backup.zip", "--key-file", "key"], False, "--key-file goes with --restore and --modules"),
    (["--modules=enterprise", "--restore=backup.zip", "--key-file=absent"], False, "absent: no such key file"),
    (["--modules=enterprise", "--restore=backup.zip", "--key-file=key"], False, "run this at a terminal"),
    (["--modules=enterprise", "--restore=backup.zip", "--key-file"], False, "usage:"),
    (["--modules", "enterprise", "--restore", "backup.zip", "--key-file", "key"], True, ""),
    (["--with-host-files"], False, "--with-host-files requires --restore"),
    (["--modules", "enterprise", "--restore", "backup.zip", "--key-file", "key", "--with-host-files"], True, ""),
], ids=["no-restore", "no-enterprise", "no-file", "no-terminal", "no-value", "accepted", "host-files-alone",
        "host-files"])
def test_installer_checks_key_file_before_anything_is_set_up(tmp_path, args, terminal, error):
    text = (ROOT / "install" / "install.sh").read_text(encoding="utf-8")
    helpers = "".join(re.findall(r"^(?:die|usage)\(\) \{.*\}\n", text, re.M))
    options = text[text.index('\nMODE=""\n'):text.index('case "$MODE" in            # the Hub')]
    script = "set -eu\nMIGRATE=0\nMIGRATE_FLAGS=()\n" + helpers + options + 'printf "%s\\n" "$KEY_FILE"\n'
    for name in ("key", "backup.zip"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    master, slave = os.openpty()
    try:
        r = subprocess.run([BASH, "-c", script, "install.sh", *args], cwd=tmp_path, capture_output=True, text=True,
                           stdin=slave if terminal else subprocess.DEVNULL, timeout=20)
    finally:
        os.close(master)
        os.close(slave)
    if error:
        assert r.returncode != 0 and error in r.stderr, (r.stdout, r.stderr)
    else:
        assert r.returncode == 0 and r.stdout.strip() == str(tmp_path / "key"), (r.stdout, r.stderr)
