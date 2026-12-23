"""T07-3, second piece: `uninstall.sh --purge` on a Hub on PostgreSQL, or with a mode record that cannot be read, asks
for a proven backup or export report outside everything it removes (`enterprise.store.purge_proof`), before it stops or
removes anything. The script's part is run up to its question, on stand-in folders: no removal line is in that part."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from spoolwarden import config, datastore_mode as dm, hostlayout
from spoolwarden.enterprise.store import audit_spool, purge_proof as pp
from spoolwarden.enterprise.store import reverse_export as rx
from moved_store_fixtures import moved_pg  # noqa: F401 - the Hub in ENTERPRISE_PG
from test_w01_t07_3 import NAMESPACE, _empty_live, _export, connection  # noqa: F401 - the export's fixtures

SCRIPT = Path(__file__).resolve().parents[2] / "install" / "uninstall.sh"       # the script under test
PASSWORD = "a made-up password"             # the made-up password of the backup of the root test
posix = pytest.mark.skipif(os.name != "posix", reason="a shell script and Linux paths")     # the Hub is Linux


# ---------------------------------------------------------------- the script, up to its question

_STUBS = {      # stand-ins on PATH: systemd and the cluster's own psql (through runuser)
    "systemctl": '#!/bin/sh\necho "$*" >> "$STUBS/systemctl"\n'
                 'case "$1" in\n'
                 '  start) case "$2" in postgresql@*) [ -e "$STUBS/dead" ] && exit 1; rm -f "$STUBS/down" ;; esac ;;\n'
                 '  is-active) for u; do :; done; grep -qxF "$u" "$STUBS/active" 2>/dev/null; exit $? ;;\n'
                 '  stop) [ -e "$STUBS/stuck" ] || { grep -vxF "$2" "$STUBS/active" > "$STUBS/left" 2>/dev/null;\n'
                 '        mv -f "$STUBS/left" "$STUBS/active" 2>/dev/null; } ;;\n'
                 'esac\nexit 0\n',
    "runuser": '#!/bin/sh\n[ ! -e "$STUBS/down" ] || exit 2\n'
               'case "$*" in\n'
               '  *pg_database*) echo spoolwarden ;;\n'
               '  *to_regclass*) [ -e "$STUBS/activated" ] && echo t || echo f ;;\n'
               '  *) echo 1 ;;\n'
               'esac\n',
}

def _head() -> str:
    """uninstall.sh up to its first stop or removal: arguments, the proof and the question."""
    text = SCRIPT.read_text(encoding="utf-8")
    head = text[:text.index("# Every unit of every module")]
    assert not [ln for ln in head.splitlines() if ln.strip().startswith(("rm -r", "systemctl", "userdel", "pg_drop"))]
    return head


@pytest.fixture
def hub(tmp_path):
    """Stand-in folders for everything the script's first part reads, and a stand-in for the installed program."""
    for name in ("authority", "trust", "etc", "pgetc", "pgvar", "systemd", "bin", "opt"):
        (tmp_path / name).mkdir()
    conftool = tmp_path / "bin" / "pg_conftool"
    conftool.write_text(f"#!/bin/sh\necho {tmp_path}/pgdata\n", encoding="utf-8")
    conftool.chmod(0o755)
    stubs = tmp_path / "stubs"              # what the stand-in cluster and services are like, one file a fact
    stubs.mkdir()
    for name, text in _STUBS.items():       # nothing here may reach the machine's own services or PostgreSQL
        (tmp_path / "bin" / name).write_text(text, encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}/bin{os.pathsep}{os.environ['PATH']}",
           "AUTHORITY_DIR": str(tmp_path / "authority"), "EXPORT_TRUST_DIR": str(tmp_path / "trust"),
           "SPOOLWARDEN_ETC": str(tmp_path / "etc"), "PG_ETC": str(tmp_path / "pgetc"),
           "PG_VAR": str(tmp_path / "pgvar"), "SYSTEMD_DIR": str(tmp_path / "systemd"),
           "SPOOLMAN_OPT": str(tmp_path / "spoolman"), "STUB_LOG": str(tmp_path / "asked"), "STUBS": str(stubs)}

    def program(answer: int = 0, again: int = 0) -> None:
        """The installed program, whose check answers `answer` and records what it is given."""
        python = tmp_path / "opt" / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text(f'#!/bin/sh\n[ "$2" != -c ] || exit 0\nprintf "%s\\n" "$@" > "$STUB_LOG"\n'
                          f'case "$*" in *--recheck*) exit {again} ;; esac\nexit {answer}\n',
                          encoding="utf-8")
        python.chmod(0o755)

    owner = {"uid": os.getuid() if os.name == "posix" else 0}      # whom the script takes for root as the record's owner

    def run(*args: str, typed: str = "purge\n", tail: str = "echo REACHED\n"):
        head = _head()
        for old, new in ((f"={hostlayout.OPT_DIR}\n", f"={tmp_path}/opt\n"),       # where the program is
                         ('[ "$(id -u)" -eq 0 ] ||', "true ||"),
                         ('%u\' -- "$f")" = 0 ]', f'%u\' -- "$f")" = {owner["uid"]} ]')):
            assert old in head
            head = head.replace(old, new)
        return subprocess.run(["bash", "-c", head + tail, "uninstall.sh", *args], env=env, input=typed,
                              capture_output=True, text=True, timeout=60)

    def cluster() -> None:
        (tmp_path / "pgetc" / "16" / "spoolwarden").mkdir(parents=True)

    def record() -> None:
        (tmp_path / "authority" / dm.RECORD_NAME).write_text("x", encoding="utf-8")

    def data(control: bytes = b"stopped once") -> Path:
        """A cluster with data in its folder."""
        cluster_dir = tmp_path / "pgetc" / "16" / "spoolwarden"
        cluster_dir.mkdir(parents=True, exist_ok=True)
        folder = tmp_path / "pgdata"
        (folder / "global").mkdir(parents=True, exist_ok=True)
        (folder / "PG_VERSION").write_text("16\n", encoding="utf-8")
        (folder / "global" / "pg_control").write_bytes(control)
        return folder

    return SimpleNamespace(path=tmp_path, env=env, run=run, program=program, cluster=cluster, record=record, owner=owner, data=data,
                           stubs=stubs, program_file=tmp_path / "opt" / "venv" / "bin" / "python",
                           asked=tmp_path / "asked", note=tmp_path / "trust" / "purge-started")


@posix
@pytest.mark.parametrize("program", [False, True])
def test_without_a_record_and_without_enterprise_a_purge_goes_on_as_before(hub, program):
    if program:
        hub.program(answer=1)
    done = hub.run("--purge")
    assert done.returncode == 0 and "REACHED" in done.stdout, done.stderr
    assert not hub.asked.exists() and not hub.note.exists()


@posix
@pytest.mark.parametrize("left", ["record", "cluster", "database.xml"])
def test_what_is_left_without_a_program_to_check_with_refuses(hub, left):
    if left == "database.xml":
        (hub.path / "etc" / "enterprise").mkdir()
        (hub.path / "etc" / "enterprise" / "database.xml").write_text("<x/>", encoding="utf-8")
    else:
        getattr(hub, left)()
    done = hub.run("--purge")
    assert done.returncode == 1 and "REACHED" not in done.stdout
    assert "Nothing was stopped or removed." in done.stderr and "Install Spoolwarden again" in done.stderr
    assert f"sudo rm -rf {hub.path}/authority" in done.stderr
    for said in ("sudo systemctl stop postgresql@16-spoolwarden", f"sudo rm -rf {hub.path}/pgetc/16/spoolwarden"):
        assert (said in done.stderr) == (left == "cluster"), done.stderr


@posix
def test_the_installed_check_is_given_every_path_and_its_refusal_ends_the_script(hub):
    hub.record()
    hub.cluster()
    (hub.path / "pgetc" / "16" / "spoolwarden" / ".fk-installed").write_text("data_folder=/seen/before\n",
                                                                             encoding="utf-8")
    hub.program(answer=1)
    done = hub.run("--purge", "--backup", "/a b/export-report.json", "--accept-older", "2026-01-02T03:04:05Z")
    assert done.returncode == 1 and "REACHED" not in done.stdout and "Type 'purge'" not in done.stderr
    assert not hub.note.exists()
    asked = hub.asked.read_text(encoding="utf-8").splitlines()
    assert asked[:3] == ["-I", "-m", "spoolwarden.enterprise.store.purge_proof"]
    pairs = list(zip(asked, asked[1:]))
    assert ("--record", f"{hub.path}/authority/{dm.RECORD_NAME}") in pairs
    assert ("--trust", f"{hub.path}/trust") in pairs
    for tree in (f"{hub.path}/authority", hostlayout.ETC_DIR, hostlayout.OPT_DIR, hostlayout.BACKUPS_DIR,
                 "/var/lib/spoolwarden-authority-archive", f"{hub.path}/pgetc/16/spoolwarden"):
        assert ("--tree", str(tree)) in pairs
    for data in (f"{hub.path}/pgdata", f"{hub.path}/pgvar/16/spoolwarden", "/seen/before"):
        assert ("--data", data) in pairs
    assert asked[-2:] == ["--backup=/a b/export-report.json", "--accept-older=2026-01-02T03:04:05Z"]


@posix
def test_the_question_comes_after_the_check_and_the_yes_alone_notes_nothing(hub):
    hub.record()
    hub.program()
    done = hub.run("--purge", typed="no\n")
    assert hub.asked.exists() and done.returncode == 1 and "Cancelled" in done.stdout and not hub.note.exists()
    done = hub.run("--purge")
    assert done.returncode == 0 and "REACHED" in done.stdout and not hub.note.exists()


def _sum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _note(hub, *, stopped: bool = True, proof: str | None = None) -> Path:
    """The note of an earlier purge, as the script writes it; the proof's path."""
    folder = hub.data()
    kept = hub.path / "proof.enc"
    kept.write_bytes(b"the proof")
    named = proof or str(kept)
    sums = f"stopped={_sum((folder / 'global' / 'pg_control').read_bytes())} {folder}\n"
    hub.note.write_text(f"cutover=c1\nproof={named}\nproof_sha256={_sum(b'the proof')}\nlast=7\n"
                        f"at=2026-01-02T03:04:05Z\n" + ("cluster=stopped\n" + sums if stopped else ""),
                        encoding="utf-8")
    return kept


@posix
@pytest.mark.parametrize("program", [False, True])
@pytest.mark.parametrize("case", ["as left", "data gone", "discard"])
def test_the_note_of_a_purge_that_stopped_the_database_goes_on_with_its_proof(hub, case, program):
    hub.record()
    _note(hub, proof="discard" if case == "discard" else None)
    if case == "data gone":
        shutil.rmtree(hub.path / "pgdata")
    if program:
        hub.program(answer=1)           # as with a half removed program: its check cannot say yes any more
    done = hub.run("--purge")
    assert done.returncode == 0 and "did not finish" in done.stdout and "REACHED" in done.stdout, done.stderr
    assert ("up to event 7 of 2026-01-02T03:04:05Z" in done.stdout) is (case != "discard")
    assert not hub.asked.exists()


@posix
@pytest.mark.parametrize("case", ["never stopped", "proof changed", "proof gone", "cluster ran since", "empty", "a link"])
def test_a_note_that_does_not_show_a_stopped_database_and_the_same_proof_counts_for_nothing(hub, case):
    hub.record()
    kept = _note(hub, stopped=case != "never stopped")
    if case == "proof changed":
        kept.write_bytes(b"another")
    elif case == "proof gone":
        kept.unlink()
    elif case == "cluster ran since":
        (hub.path / "pgdata" / "global" / "pg_control").write_bytes(b"started again")
    elif case == "empty":
        hub.note.write_text("", encoding="utf-8")
    elif case == "a link":
        hub.note.rename(hub.path / "trust" / "other")
        hub.note.symlink_to(hub.path / "trust" / "other")
    done = hub.run("--purge")
    assert done.returncode == 1 and "REACHED" not in done.stdout and "did not finish" not in done.stdout
    hub.program(answer=1)
    assert hub.run("--purge").returncode == 1 and hub.asked.exists()


def test_the_installer_removes_the_note():
    text = SCRIPT.with_name("install.sh").read_text(encoding="utf-8")
    assert "\nrm -f /etc/spoolwarden-export-trust/purge-started " in text


# ---------------------------------------------------------------- a Hub on files beside a cluster that holds a database

@posix
@pytest.mark.parametrize("mode", dm.FILE_MODES)
@pytest.mark.parametrize("state", ["not activated", "activated", "stopped, starts", "stopped for good"])
def test_a_file_mode_beside_an_activated_conversion_asks_for_a_proof(hub, mode, state):
    _write_record(hub, _rendered(mode))
    hub.data()
    hub.program(answer=1)
    if state != "not activated":
        (hub.stubs / "activated").touch()
    if state.startswith("stopped"):
        (hub.stubs / "down").touch()
    if state == "stopped for good":
        (hub.stubs / "dead").touch()
    done = hub.run("--purge")
    if state == "not activated":
        assert done.returncode == 0 and "REACHED" in done.stdout and not hub.asked.exists(), done.stderr
        return
    assert done.returncode == 1 and "REACHED" not in done.stdout
    asked = hub.asked.read_text(encoding="utf-8").splitlines()
    assert "--activated" in asked and asked[asked.index("--read") + 1] == mode
    assert asked[asked.index("--cluster") + 1] == "16/spoolwarden"
    if state == "stopped, starts":
        assert "start postgresql@16-spoolwarden.service" in (hub.stubs / "systemctl").read_text(encoding="utf-8")
    hub.program_file.unlink()                               # without the program there is nothing to check with
    done = hub.run("--purge")
    assert done.returncode == 1 and "Install Spoolwarden again" in done.stderr and "REACHED" not in done.stdout


@posix
def test_the_check_is_told_what_the_script_could_read(hub):
    path = _write_record(hub, _rendered(dm.HOME))
    path.chmod(0o666)
    hub.program(answer=1)
    assert hub.run("--purge").returncode == 1
    asked = hub.asked.read_text(encoding="utf-8").splitlines()
    assert asked[asked.index("--read") + 1] == "" and "--activated" not in asked


# ---------------------------------------------------------------- after the word

def _last_check(hub, **env) -> subprocess.CompletedProcess:
    """The script's part between the word and the first removal."""
    text = SCRIPT.read_text(encoding="utf-8")
    block = text[text.index("# BEGIN last check"):text.index("# END last check")]
    control = text[text.index("control_sum() {"):].split("\n", 1)[0]
    facts = hub.path / "facts"
    facts.write_text("proof=/x\nlast=3\n", encoding="utf-8")
    values = (f'PURGE=1 NEEDS_PROOF=1 NOTED=0 KIT_SPOOLMAN=1 UNITS="a.service b.timer" CLUSTERS=(16/spoolwarden) '
              f'PURGE_DATA=("{hub.path}/pgdata") proof_args=(--record r) FK_VENV="{hub.path}/opt/venv" PROVER=p '
              f'EXPORT_TRUST_DIR="{hub.path}/trust" PURGE_NOTE="{hub.note}" FACTS="{facts}"')
    return subprocess.run(["bash", "-euc", f"{control}\n{values}\n{block}\necho REMOVING"], env={**hub.env, **env},
                          capture_output=True, text=True, timeout=30)


@posix
@pytest.mark.parametrize("case", ["yes", "no", "cluster stays"])
def test_after_the_word_the_services_stop_and_the_check_looks_again(hub, case):
    hub.data()
    hub.program(again=1 if case == "no" else 0)
    (hub.stubs / "active").write_text("a.service\n" + ("postgresql@16-spoolwarden.service\n"), encoding="utf-8")
    if case == "cluster stays":
        (hub.stubs / "stuck").touch()
    done = _last_check(hub)
    log = (hub.stubs / "systemctl").read_text(encoding="utf-8").splitlines()
    assert "--recheck" in hub.asked.read_text(encoding="utf-8").splitlines()
    assert log.index("stop a.service") < log.index("stop b.timer")
    if case == "no":
        assert done.returncode == 1 and "REMOVING" not in done.stdout and not hub.note.exists()
        assert "start a.service" in log and "start b.timer" not in log     # only what ran before
        assert "stop postgresql@16-spoolwarden.service" not in log
        return
    assert done.returncode == 0 and "REMOVING" in done.stdout, done.stderr
    if case == "cluster stays":
        assert not hub.note.exists()
        return
    said = hub.note.read_text(encoding="utf-8").splitlines()
    assert said == ["proof=/x", "last=3", "cluster=stopped", f"stopped={_sum(b'stopped once')} {hub.path}/pgdata"]


@posix
def test_the_note_is_gone_once_the_program_is_used_again_and_a_plain_uninstall_asks_nothing(hub):
    hub.record()
    hub.program(answer=1)
    hub.note.touch()
    done = hub.run()
    assert done.returncode == 0 and "REACHED" in done.stdout and not hub.asked.exists() and not hub.note.exists()


@posix
def test_a_finished_purge_drops_its_note_and_keeps_the_key(hub):
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index('    if [ -z "$LEFT_PG" ]; then                          # nothing is left')
    block = text[start:text.index("    ALL_DATA=", start)]
    key = hub.path / "trust" / "export.pub"
    for left, kept in (("16/spoolwarden", True), ("", False)):
        hub.note.touch()
        key.touch()
        env = {**hub.env, "LEFT_PG": left, "PURGE_NOTE": str(hub.note)}
        subprocess.run(["bash", "-euc", block], env=env, check=True, timeout=30)
        assert hub.note.exists() is kept and key.exists()


@posix
def test_a_plain_uninstall_says_how_to_install_again(hub):
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    start = next(n for n, ln in enumerate(lines) if "Run again with --purge to delete them too." in ln)
    block = "\n".join(lines[start + 1:lines.index("    fi", start) + 1])
    record = hub.path / "authority" / dm.RECORD_NAME
    env = {**hub.env, "MODE_RECORD": str(record), "NEEDS_PROOF": "1"}
    assert subprocess.run(["bash", "-euc", block], env=env, capture_output=True, text=True).stdout == ""
    hub.record()
    out = subprocess.run(["bash", "-euc", block], env=env, capture_output=True, text=True).stdout
    assert "sudo ./install.sh" in out and f"binds to the kept database record\n({record})" in out
    assert "needs that install, to check a backup" in out
    out = subprocess.run(["bash", "-euc", block], env={**env, "NEEDS_PROOF": "0"}, capture_output=True, text=True).stdout
    assert "sudo ./install.sh" in out and "check a backup" not in out


# ---------------------------------------------------------------- the script's own reading of the record

def _write_record(hub, data: bytes) -> Path:
    path = hub.path / "authority" / dm.RECORD_NAME
    path.write_bytes(data)
    path.chmod(0o644)
    return path


def _rendered(mode: str) -> bytes:
    extra = {"earlier_mode": dm.HOME} if mode == dm.MIGRATING else {}
    return dm.render(dm.Record(mode, generation=3, changed_at="2026-01-02T03:04:05Z", release="1.2.0", **extra))


@posix
@pytest.mark.parametrize("program", [False, True])
@pytest.mark.parametrize("mode", dm.MODES)
def test_the_script_itself_reads_the_mode_and_only_a_hub_on_files_purges_as_before(hub, mode, program):
    _write_record(hub, _rendered(mode))
    hub.cluster()
    if program:
        hub.program(answer=1)
    done = hub.run("--purge")
    files = mode in (dm.HOME, dm.LEGACY_SPLIT)
    assert done.returncode == (0 if files else 1), done.stdout + done.stderr
    assert ("REACHED" in done.stdout) is files
    assert hub.asked.exists() is (program and not files) and not (files and hub.note.exists())


_HOME = _rendered(dm.HOME)                      # a Hub on files' record, as the Hub writes it
_MODE_LINE = b"  <mode>HOME</mode>\n"           # its one mode element
_DAMAGED = {                                    # each is the record of a Hub on files with one thing wrong
    "second mode element": _HOME.replace(_MODE_LINE, _MODE_LINE + b"  <mode>ENTERPRISE_PG</mode>\n"),
    "second on one line": _HOME.replace(b"  <earlier-mode />", b"  <mode>ENTERPRISE_PG</mode>"),
    "changed mode": _HOME.replace(b">HOME<", b">LEGACY_SPLIT<"),
    "wrong checksum": _HOME.replace(b"<generation>3<", b"<generation>4<"),
    "cut": _HOME[:-20],
    "no last newline": _HOME[:-1],
    "a byte of nothing": _HOME.replace(_MODE_LINE, b"  <mode>HOME</mode>\0\n"),
    "a comment": _HOME.replace(_MODE_LINE, b"  <!-- <mode>HOME</mode> -->\n"),
    "a line more": _HOME + b"<mode>HOME</mode>\n",
    "not xml": b"HOME\n",
    "empty": b"",
}


@posix
@pytest.mark.parametrize("damage", [*_DAMAGED, "link", "linked folder", "not root's", "writable by others", "folder"])
def test_a_record_that_is_not_exactly_the_hubs_counts_as_unreadable(hub, damage):
    path = _write_record(hub, _DAMAGED.get(damage, _HOME))
    assert damage not in _DAMAGED or _DAMAGED[damage] != _HOME
    if damage == "link":
        path.replace(hub.path / "elsewhere.xml")
        path.symlink_to(hub.path / "elsewhere.xml")
    elif damage == "linked folder":
        path.parent.rename(hub.path / "real")
        path.parent.symlink_to(hub.path / "real")
    elif damage == "not root's":
        hub.owner["uid"] += 1
    elif damage == "writable by others":
        path.chmod(0o666)
    elif damage == "folder":
        path.unlink()
        path.mkdir()
    done = hub.run("--purge")
    assert done.returncode == 1 and "REACHED" not in done.stdout, done.stdout
    assert "Nothing was stopped or removed." in done.stderr


@posix
@pytest.mark.parametrize("args", [("--backup", "f"), ("--purge", "--backup"), ("--purge", "--password", "x")])
def test_other_arguments_are_refused(hub, args):
    done = hub.run(*args)
    assert done.returncode == 2 and "usage:" in done.stderr and "REACHED" not in done.stdout


@posix
def test_the_checked_list_holds_every_folder_the_script_removes(hub):
    kit = Path(hostlayout.ETC_DIR).name                     # the name the units still carry
    for name in (f"{kit}-station", f"{kit}-moonraker-inventory", kit, "spoolwarden-datastore-check",
                 "postgresql@16-spoolwarden", "spoolman"):
        (hub.path / "systemd" / f"{name}.service.d").mkdir()
    after = SCRIPT.read_text(encoding="utf-8").split("# END purge proof", 1)[1].splitlines()
    removed = []
    for line in (ln.strip() for ln in after):
        if line.startswith("rm -rf ") and line not in ('rm -rf "$d"', 'rm -rf "$REMOTE_KEPT"'):
            removed.append(line[len("rm -rf "):].split("  #")[0])
        elif line.startswith("for d in ") and ".service.d" in line:
            removed.append(line[len("for d in "):].removesuffix("; do"))
    assert len(removed) >= 10
    tail = 'printf "%s\\n" "${PURGE_TREES[@]}"\necho ==\n' + "".join(f'printf "%s\\n" {w}\n' for w in removed)
    done = hub.run(typed="", tail=tail)
    listed, words = (part.split() for part in done.stdout.split("==\n"))
    assert words and not set(words) - set(listed), sorted(set(words) - set(listed))


# ---------------------------------------------------------------- the check: modes and places

def _main(record: Path, trust: Path, *more: str) -> int:
    return pp.main(["--record", str(record), "--trust", str(trust), *more])


@posix
@pytest.mark.parametrize("mode", dm.MODES)
def test_only_a_hub_on_files_goes_on_without_a_proof(monkeypatch, tmp_path, capsys, mode):
    state = dm.ModeState(mode, record=SimpleNamespace(cutover_id="c"))
    monkeypatch.setattr(dm, "read_mode", lambda path: state)
    files = mode in (dm.HOME, dm.LEGACY_SPLIT)
    assert _main(tmp_path / "r", tmp_path) == (0 if files else 1)
    assert (f"the database mode of this Hub is {mode}" in capsys.readouterr().err) is not files


@posix
def test_a_record_that_cannot_be_read_refuses(tmp_path, capsys):
    assert _main(tmp_path / "none.xml", tmp_path) == 1
    (tmp_path / "bad.xml").write_text("not a record", encoding="utf-8")
    assert _main(tmp_path / "bad.xml", tmp_path) == 1
    err = capsys.readouterr().err
    assert err.count("unreadable or missing") == 2
    assert "No new backup or export" in err and "datastore export-legacy" not in err


@posix
def test_a_purged_folder_is_known_by_every_name(tmp_path):
    for name in ("gone/sub", "kept", "view"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "gone")
    purged = pp.Purged([str(tmp_path / "gone")], mounts=[(Path("/"), "8:1", Path("/"))])
    for path in ("gone", "gone/sub/file", "link/file", "kept/../gone/file"):
        assert purged.holds(tmp_path / path), path
    assert not purged.holds(tmp_path / "kept" / "file") and not purged.holds(tmp_path / "gone-not")
    # `view` shows gone/sub by a bind mount, and another disk is mounted inside the purged folder, seen at `other` too
    mounts = [(Path("/"), "8:1", Path("/")), (tmp_path / "view", "8:1", tmp_path / "gone" / "sub"),
              (tmp_path / "gone" / "disk", "8:2", Path("/")), (tmp_path / "other", "8:2", Path("/"))]
    purged = pp.Purged([str(tmp_path / "gone")], mounts=mounts)
    assert purged.holds(tmp_path / "view" / "file") and purged.holds(tmp_path / "other" / "file")
    assert not purged.holds(tmp_path / "kept" / "file")


@posix
def test_where_a_data_folder_s_links_lead_counts_too(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "wal").mkdir()
    (tmp_path / "data" / "pg_wal").symlink_to(tmp_path / "wal")
    assert pp._data_links([str(tmp_path / "data")]) == [str(tmp_path / "wal")]


def test_the_mount_table_is_read(tmp_path):
    table = tmp_path / "mountinfo"
    table.write_text("25 1 8:1 /a\\040b /mnt/c\\040d rw shared:1 - ext4 /dev/sda1 rw\n", encoding="utf-8")
    assert pp._mounts(table) == [(Path("/mnt/c d"), "8:1", Path("/a b"))]


def test_a_database_that_does_not_answer_is_none(monkeypatch):
    from spoolwarden.enterprise.store import admin_ops

    def down(**_):
        raise OSError("down")

    monkeypatch.setattr(admin_ops, "open_owner_connection", down)
    assert pp._connect() is None


# ---------------------------------------------------------------- the check: an export's report

@pytest.fixture
def exported(moved_pg, connection, pg_cluster, pg_db, tmp_path, monkeypatch):
    """An export of a converted Hub, outside what is purged, and how to run the check on it."""
    import psycopg

    keys = tmp_path / "keys"
    out = tmp_path / "kept" / "out"
    out.parent.mkdir(mode=0o700)
    keys.mkdir()
    report = _export(connection, _empty_live(tmp_path), out, private=keys / "export.key",
                     public=keys / "trust" / "export.pub")
    database = {"up": True}
    monkeypatch.setattr(pp, "_connect", lambda: psycopg.connect(
        pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True) if database["up"] else None)

    def run(*more: str, proof: Path = out / rx.REPORT) -> int:
        return _main(dm.record_path(), keys / "trust", "--backup", str(proof), *more)

    return SimpleNamespace(run=run, out=out, report=report, database=database, path=tmp_path)


def _event(kind: str) -> None:
    from spoolwarden import events

    events.store().write(kind, "hub", "hub")


@posix
def test_a_report_of_this_installation_is_proof_and_the_audit_records_go_beside_it(exported, capsys):
    spool = audit_spool.spool_dir("root")
    spool.mkdir(parents=True, exist_ok=True)
    (spool / "waiting.jsonl").write_bytes(b"not yet in the database\n")
    _event("backup.finished")        # the backup's own note: no data
    assert exported.run() == 0, capsys.readouterr().err
    said = capsys.readouterr().out
    assert "0 days and 0 hours ago" in said and "Proven:" in said
    assert f"holds everything recorded up to event 0 of {exported.report['written_at']}; changes that make no event " \
        "are not seen." in said
    (copy,) = exported.path.glob("kept/spoolwarden-audit-copy-*")
    assert (copy / "root" / "waiting.jsonl").read_bytes() == b"not yet in the database\n"
    rows = [json.loads(x) for x in (copy / "audit-events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows and "backup.finished" in {r["kind"] for r in rows}
    assert os.stat(copy).st_mode & 0o777 == 0o700


@posix
def test_newer_events_and_a_silent_database_need_the_time_typed(exported, capsys):
    stamp = exported.report["written_at"]
    _event("auth.denied")
    assert exported.run() == 1
    err = capsys.readouterr().err
    assert "holds 1 events newer than the snapshot" in err and f"--accept-older {stamp}" in err
    assert exported.run("--accept-older", "2020-01-01T00:00:00Z") == 1
    assert not list(exported.path.glob("kept/spoolwarden-audit-copy-*"))
    assert exported.run("--accept-older", stamp) == 0
    exported.database["up"] = False
    assert exported.run() == 1
    assert "cannot be asked" in capsys.readouterr().err
    assert exported.run("--accept-older", stamp) == 0


@posix
def test_what_the_hub_writes_when_it_stops_and_starts_does_not_make_a_proof_older(exported, capsys):
    from spoolwarden import event_sink, events

    store = events.store()
    for kind in pp.START_EVENTS:
        data = {"key": "printer-offline:p1"} if kind == "condition.cleared" else {}    # that kind names what it clears
        store.write(kind, {"type": "hub", "id": "h1"}, event_sink.HUB, data)
    assert exported.run() == 0, capsys.readouterr().err
    capsys.readouterr()
    store.write("check.ok", {"type": "hub", "id": "h1"}, "user")   # the same kind, caused by a person
    store.write("printer.online", {"type": "printer", "id": "p1"}, event_sink.HUB)       # the Hub notes it, a printer caused it
    store.write("print.finished", {"type": "printer", "id": "p1"}, event_sink.HUB)
    assert exported.run() == 1
    assert "holds 3 events newer than the snapshot" in capsys.readouterr().err


@posix
def test_a_report_inside_a_purged_folder_or_with_a_file_in_one_is_refused(exported, capsys):
    kept = exported.path / "kept"
    link = exported.path / "link"
    link.symlink_to(exported.out)
    assert exported.run("--tree", str(kept)) == 1
    assert exported.run("--tree", str(exported.out), proof=link / rx.REPORT) == 1
    assert "the proof" in capsys.readouterr().err
    assert exported.run("--tree", str(exported.out / "native")) == 1
    assert "the export's file" in capsys.readouterr().err
    assert exported.run("--data", str(kept)) == 1
    os.link(exported.out / rx.REPORT, exported.path / "second-name")
    assert exported.run() == 0
    assert "hard links" in capsys.readouterr().out


@posix
def test_a_changed_export_or_another_installation_s_is_refused(exported, monkeypatch, capsys):
    read = dm.read_mode
    other = dm.ModeState(dm.ENTERPRISE_PG, record=SimpleNamespace(cutover_id="another"))
    monkeypatch.setattr(dm, "read_mode", lambda path: other)
    assert exported.run() == 1
    assert "another installation" in capsys.readouterr().err
    monkeypatch.setattr(dm, "read_mode", read)
    (exported.out / "native" / "audit.event.json").unlink()
    assert exported.run() == 1
    assert "missing: native/audit.event.json" in capsys.readouterr().err


@posix
def test_no_file_and_a_password_that_cannot_be_asked_for(exported, monkeypatch, capsys):
    assert exported.run(proof=exported.path / "none.zip.enc") == 1
    assert "is not a file" in capsys.readouterr().err
    plain = exported.path / "kept" / "plain.zip"
    plain.write_bytes(b"PK")
    assert exported.run(proof=plain) == 1
    assert "password cannot be asked for" in capsys.readouterr().err


# ---------------------------------------------------------------- the check: history, tables, the second look

def _sql(pg_cluster, pg_db, *statements: str) -> None:
    import psycopg

    with psycopg.connect(pg_cluster.conninfo(dbname=pg_db), autocommit=True) as found:
        found.execute("SET session_replication_role = replica")     # past the guards: this imitates a restored disk
        for statement in statements:
            found.execute(statement)


def _hub_event(kind: str) -> None:
    """An event of the security chain (auth.denied) or one outside it (print.finished)."""
    from spoolwarden import event_sink, events

    events.store().write(kind, {"type": "printer" if kind == "print.finished" else "hub", "id": "p1"}, event_sink.HUB)


@posix
@pytest.mark.parametrize("kind", ["auth.denied", "print.finished"])
def test_events_written_again_under_old_numbers_make_the_proof_worthless(moved_pg, connection, pg_cluster, pg_db,
                                                                         tmp_path, monkeypatch, capsys, kind):
    import psycopg

    keys = tmp_path / "keys"
    out = tmp_path / "kept" / "out"
    out.parent.mkdir(mode=0o700)
    keys.mkdir()
    for _ in range(3):
        _hub_event(kind)
    _export(connection, _empty_live(tmp_path), out, private=keys / "export.key", public=keys / "trust" / "export.pub")
    monkeypatch.setattr(pp, "_connect", lambda: psycopg.connect(
        pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), autocommit=True))
    args = (dm.record_path(), keys / "trust", "--backup", str(out / rx.REPORT))
    assert _main(*args) == 0, capsys.readouterr().err
    time.sleep(1.1)
    _sql(pg_cluster, pg_db, "DELETE FROM audit.event",
         "UPDATE audit.chain_head SET last_id = 0, chain_id = 0, chain_hash = decode(repeat('00', 32), 'hex')")
    for _ in range(3):
        _hub_event(kind)
    assert _main(*args) == 1
    assert "are not the ones the snapshot has" in capsys.readouterr().err


@posix
def test_another_chain_hash_alone_is_another_history(connection, moved_pg):
    _event("auth.denied")
    last, right = connection.execute("SELECT last_id, encode(chain_hash, 'hex') FROM audit.chain_head").fetchone()
    proof = {"last": last, "hash": right, "stored": None}
    assert pp._same_history(connection, proof)
    assert not pp._same_history(connection, {**proof, "hash": "11" * 32})


@posix
def test_a_change_without_an_event_in_what_people_edit_is_seen(exported, pg_cluster, pg_db, capsys):
    _sql(pg_cluster, pg_db, "INSERT INTO inventory.setting (key, value) VALUES ('currency', '\"EUR\"') "
                            "ON CONFLICT (key) DO UPDATE SET value = excluded.value")
    assert exported.run() == 1
    assert "changed since the snapshot (inventory.setting)" in capsys.readouterr().err
    assert exported.run("--accept-older", exported.report["written_at"]) == 0


@posix
@pytest.mark.parametrize("key,refused", [(None, False), ("a_persons_field", True)])
def test_the_fields_the_hub_adds_itself_are_no_change_and_a_person_s_are(exported, pg_cluster, pg_db, capsys, key,
                                                                         refused):
    from spoolwarden.inventory_meta import KIT_FIELDS

    entity, own, kind = KIT_FIELDS[0]
    _sql(pg_cluster, pg_db, f"DELETE FROM inventory.field WHERE entity = '{entity}' AND key = '{key or own}'",
         "INSERT INTO inventory.field (entity, key, name, \"order\", field_type) "
         f"VALUES ('{entity}', '{key or own}', 'n', 0, '{kind}')")
    assert exported.run() == (1 if refused else 0), capsys.readouterr()
    assert ("inventory.field" in capsys.readouterr().err) is refused


@posix
@pytest.mark.parametrize("change", ["nothing", "event", "setting", "proof gone", "proof changed", "silent"])
def test_the_second_look_refuses_whatever_came_after_the_first(exported, pg_cluster, pg_db, capsys, change):
    facts = exported.path / "facts"
    assert exported.run("--facts", str(facts)) == 0, capsys.readouterr().err
    if change == "event":
        _event("auth.denied")
    elif change == "setting":
        _sql(pg_cluster, pg_db, "INSERT INTO inventory.setting (key, value) VALUES ('currency', '\"EUR\"') "
                                "ON CONFLICT (key) DO UPDATE SET value = excluded.value")
    elif change == "proof gone":
        (exported.out / rx.REPORT).unlink()
    elif change == "proof changed":
        (exported.out / "native" / "audit.event.json").write_bytes(b"{}")
    elif change == "silent":
        exported.database["up"] = False
    capsys.readouterr()
    code = _main(dm.record_path(), exported.path / "keys" / "trust", "--facts", str(facts), "--recheck")
    assert code == (0 if change == "nothing" else 1)
    err = capsys.readouterr().err
    assert ("Nothing was removed." in err) is (change != "nothing")
    assert "Nothing was stopped" not in err


# ---------------------------------------------------------------- the check: giving a database up

def _state(monkeypatch, mode: str, up: bool) -> None:
    monkeypatch.setattr(dm, "read_mode", lambda path: dm.ModeState(mode, record=SimpleNamespace(cutover_id="c")))
    database = SimpleNamespace(close=lambda: None) if up else None
    monkeypatch.setattr(pp, "_connect", lambda: database)


@posix
@pytest.mark.parametrize("mode,up", [(dm.RECOVERY_REQUIRED, True), (dm.MIGRATING, True), (dm.ENTERPRISE_PG, False),
                                     (dm.HOME, True)])
def test_where_no_new_proof_can_be_made_the_named_cluster_is_given_up(monkeypatch, tmp_path, capsys, mode, up):
    _state(monkeypatch, mode, up)
    facts = tmp_path / "facts"
    more = ("--activated",) if mode == dm.HOME else ()
    more += ("--cluster", "16/spoolwarden", "--facts", str(facts))
    assert _main(tmp_path / "r", tmp_path, *more) == 1
    err = capsys.readouterr().err
    assert "--discard-database 16/spoolwarden" in err and "export-legacy" not in err and "backup create" not in err
    assert _main(tmp_path / "r", tmp_path, *more, "--discard-database", "17/spoolwarden") == 1
    assert _main(tmp_path / "r", tmp_path, *more, "--discard-database", "16/spoolwarden") == 0
    assert "Giving up the database in cluster 16/spoolwarden" in capsys.readouterr().out
    assert "proof=discard\n" in facts.read_text(encoding="utf-8")


@posix
def test_while_a_proof_can_be_made_no_database_is_given_up(monkeypatch, tmp_path, capsys):
    _state(monkeypatch, dm.ENTERPRISE_PG, True)
    assert _main(tmp_path / "r", tmp_path, "--cluster", "16/spoolwarden") == 1
    assert "--discard-database" not in capsys.readouterr().err
    assert _main(tmp_path / "r", tmp_path, "--cluster", "16/spoolwarden",
                 "--discard-database", "16/spoolwarden") == 1
    assert "can still be made" in capsys.readouterr().err


def test_a_file_mode_the_script_could_not_read_does_not_pass_the_check(monkeypatch, tmp_path, capsys):
    _state(monkeypatch, dm.HOME, True)
    assert _main(tmp_path / "r", tmp_path, "--read", dm.HOME) == 0
    assert _main(tmp_path / "r", tmp_path, "--read", "") == 1
    assert "unreadable or missing" in capsys.readouterr().err


def test_every_command_the_refusal_prints_is_one_the_hub_has():
    from spoolwarden import cli

    printed = [ln.strip() for ln in pp.WAY_ON.splitlines() if ln.strip().startswith("sudo spoolwarden ")]
    assert [ln.split()[2:4] for ln in printed] == [["backup", "password"], ["datastore", "export-legacy"],
                                                   ["backup", "create"]]
    for line in printed:
        cli._build_parser()[0].parse_args(line.split()[2:])


def test_a_mount_table_without_a_root_mount_refuses(tmp_path):
    with pytest.raises(pp.Refused, match="cannot be told"):
        pp.Purged([str(tmp_path / "gone")], mounts=[(Path("/proc"), "0:5", Path("/"))])


# ---------------------------------------------------------------- the check: a real backup, as root

@posix
@pytest.mark.skipif(shutil.which("unshare") is None
                    or subprocess.run([*NAMESPACE, "true"], capture_output=True).returncode != 0,
                    reason="needs user namespaces")
def test_as_root_an_encrypted_backup_is_read_whole_before_it_counts(moved_pg, pg_db, pg_cluster, tmp_path,
                                                                    monkeypatch):
    for name in ("state", "web", "inventory", "backups", "opt"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("SPOOLWARDEN_ETC", str(config.paths().etc))
    for name in ("STATE", "WEB_STATE", "BACKUPS", "OPT"):
        monkeypatch.setenv(f"SPOOLWARDEN_{name}", str(tmp_path / name))
    monkeypatch.setenv("SPOOLWARDEN_NO_SYSTEMD", "1")
    config.save({**config.load(), "inventory_backend": "native"})     # as on a converted Hub
    (config.paths().etc / "backup_password").write_text(PASSWORD + "\n", encoding="utf-8")
    here = Path(__file__).resolve().parent
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(here.parent), str(here),
                                                        os.environ.get("PYTHONPATH", "")])}
    done = subprocess.run([*NAMESPACE, sys.executable, str(here / "purge_proof_root_driver.py"),
                           str(dm.record_path()), pg_cluster.conninfo(dbname=pg_db, user="sw_owner"), str(tmp_path),
                           PASSWORD], env=env, capture_output=True, text=True, timeout=240)
    assert done.returncode == 0, done.stdout + done.stderr
    got = json.loads(next(x for x in done.stdout.splitlines() if x.startswith("RESULT "))[7:])
    assert got["codes"] == {"hard linked": 0, "good": 0, "wrong password": 1, "cut": 1, "password purged": 1, "purged": 1,
                            "other installation": 1}, done.stdout + done.stderr
    assert got["copies"] == 2
    for said in ("cannot be read whole", "the password file", f"the proof {tmp_path / 'purged'}", "another installation"):
        assert said in done.stderr, done.stderr
    assert PASSWORD not in done.stdout + done.stderr
