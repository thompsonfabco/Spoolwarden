"""The "installed" marker says that the files it stands for are on the disk: the REAL install/install.sh runs in a user
and mount namespace with /etc, /opt, /usr/local/bin and /var/lib of its own, and every command that writes, removes or
flushes is traced with whether the marker was there when it ran."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from spoolwarden import apply, envnames, hostlayout, release, safe_fs, status, updates
from spoolwarden.apply import Action, executor, packages

ROOT = Path(__file__).resolve().parents[2]    # the checkout
NAMESPACE = ["unshare", "--user", "--map-root-user", "--map-auto", "--mount"]    # root in a namespace of its own
OPT, ETC, STATE = hostlayout.OPT_DIR, hostlayout.ETC_DIR, hostlayout.STATE_DIR    # the installer's folders
USER = hostlayout.HUB_USER    # the service's user; the program's old command has the same name
MARKER = f"{OPT}/.f" "k-installed"    # the file that says the program is installed
TRACED = ("chmod", "chown", "cp", "install", "mv", "rm", "sync")    # the real commands the trace wraps

# The mounts, inside the namespace: nothing written here is seen outside it.
PRIVATE = r"""set -eu
w=$1
mkdir "$w/etc" && cp -a /etc/. "$w/etc/" 2>/dev/null || true
grep -q '^@USER@:' "$w/etc/passwd" || { echo '@USER@:x:990:990::/nonexistent:/usr/sbin/nologin' >> "$w/etc/passwd"
    echo '@USER@:x:990:' >> "$w/etc/group"; }
rm -rf "$w@ETC@" "$w/etc/spoolwarden-authority" "$w/etc/spoolwarden-export-trust"
mount --bind "$w/etc" /etc
for d in /opt /usr/local/bin /var/lib /var/backups /run; do mount -t tmpfs tmpfs "$d"; done
install -d -m 700 /etc/spoolwarden-authority
mkdir -p /run/systemd/system    # install.sh asks whether systemd runs
if [ "$2" = old ]; then    # a marked install of an earlier Python, which this run rebuilds
    mkdir -p @OPT@/venv/bin && : > @OPT@/venv/earlier && echo 'Python 3.0.0' > @MARKER@
fi
export PATH="$w/bin:$PATH" TRACE="$w/trace"
rc=0; bash "$w/stage/install.sh" --mode server </dev/null || rc=$?
if [ -f @MARKER@ ]; then cp @MARKER@ "$w/marker"; fi
umount /etc && rm -rf "$w/etc"    # its copies belong to mapped ids, which only this namespace can remove
exit $rc
""".replace("@USER@", USER).replace("@ETC@", ETC).replace("@OPT@", OPT).replace("@MARKER@", MARKER)

# A traced command: its name, its arguments, and whether the marker was there. SYNC_FAILS: a disk without room.
STUB = """#!/bin/bash
m=no; [ ! -e {marker} ] || m=yes
echo "$m {name} $*" >> "$TRACE"
[ {name} != sync ] || [ "$1" != -f ] || [ -z "${{SYNC_FAILS:-}}" ] || {{ echo 'sync: No space left on device' >&2; exit 1; }}
exec {real} "$@"
"""

# The program's Python: pip leaves the two commands, the database mode reads HOME, anything else succeeds.
VENV_PYTHON = """#!/bin/bash
m=no; [ ! -e {marker} ] || m=yes
here=$(dirname "$0")
case "$*" in
    "-m pip install"*)
        echo "$m pip $*" >> "$TRACE"
        for c in {user} spoolwarden; do printf '#!/bin/bash\\nexit 0\\n' > "$here/$c"; /usr/bin/chmod 755 "$here/$c"; done ;;
    *read_mode*) echo HOME ;;
esac
exit 0
"""


def _script(path: Path, body: str) -> None:
    path.write_text(body, newline="\n")
    path.chmod(0o755)


@pytest.fixture(scope="module")
def host():
    """Skips where install.sh's own host checks would refuse, or where no namespace can be made."""
    if os.name == "nt":
        pytest.skip("bash and a Linux host")
    release = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines() if "=" in line)
    if release.get("ID") != "ubuntu" or int(release.get("VERSION_ID", '"0"').strip('"').split(".")[0]) < 24:
        pytest.skip("install.sh checks for Ubuntu 24.04 or newer")
    probe = [*NAMESPACE, "mount", "-t", "tmpfs", "tmpfs", "/opt"]
    if not shutil.which("unshare") or subprocess.run(probe, capture_output=True).returncode != 0:
        pytest.skip("no user and mount namespace")


def _install(tmp_path: Path, before: str, **env: str) -> tuple[subprocess.CompletedProcess, list[tuple[str, str]]]:
    """Run install.sh from a release-shaped folder; (the process, the trace as (marker there, command))."""
    stage, stubs = tmp_path / "stage", tmp_path / "bin"
    shutil.copytree(ROOT / "install", stage / "install")
    shutil.copy(ROOT / "install" / "install.sh", stage / "install.sh")
    for name in ("panel/intake-panel.bin", "panel/intake-panel-program.bin", "panel/VERSION",
                 "reader/printer-station.bin", "reader/VERSION"):
        (stage / "install" / name).parent.mkdir(exist_ok=True)
        (stage / "install" / name).write_text("1\n")
    for wheel in ("spoolwarden-0.8.0-py3-none-any.whl", "filament" + "_kit-0.8.0-py3-none-any.whl"):    # the stub dist
        (stage / wheel).write_bytes(b"")
    stubs.mkdir()
    for name in TRACED:
        _script(stubs / name, STUB.format(marker=MARKER, name=name, real=shutil.which(name)))
    for name in ("apt-get", "useradd", "systemctl", "runuser"):
        _script(stubs / name, "#!/bin/bash\n[ \"$1\" != is-active ] || { echo inactive; exit 3; }\nexit 0\n")
    _script(stubs / "pgrep", "#!/bin/bash\nexit 1\n")
    venv_python = tmp_path / "venv-python"
    _script(venv_python, VENV_PYTHON.format(marker=MARKER, user=USER))
    _script(stubs / "python3", "#!/bin/bash\n"
            'if [ "$1 $2" = "-m venv" ]; then /usr/bin/mkdir -p "$3/bin" "$3/lib" && '
            f'exec /usr/bin/cp {venv_python} "$3/bin/python"; fi\n'
            'exec /usr/bin/python3 "$@"\n')
    done = subprocess.run([*NAMESPACE, "bash", "-c", PRIVATE, "install", str(tmp_path), before], capture_output=True,
                          text=True, timeout=180, env={**os.environ, **env})
    trace = tmp_path / "trace"
    lines = trace.read_text().splitlines() if trace.exists() else []
    return done, [tuple(line.split(" ", 1)) for line in lines]


def _where(trace: list[tuple[str, str]], start: str) -> list[int]:
    return [i for i, (_marker, command) in enumerate(trace) if command.startswith(start)]


def test_everything_put_down_is_flushed_before_the_marker_is_written(host, tmp_path):
    done, trace = _install(tmp_path, "new")
    assert done.returncode == 0, done.stdout + done.stderr
    flushes = _where(trace, f"sync -f {OPT}")
    assert len(flushes) == 1, trace    # one flush of the whole filesystem in an install
    flush = flushes[0]
    assert trace[flush][1] == f"sync -f {OPT} {STATE} /usr/local/bin", trace
    put = [i for name in ("pip ", "install ", "cp ", "chmod ", "chown ") for i in _where(trace, name)
           if trace[i][0] == "no" and OPT in trace[i][1]]
    named = _where(trace, f"mv -f {MARKER}.tmp {MARKER}")
    assert put and len(named) == 1 and max(put) < flush < named[0], trace
    assert trace[flush][0] == "no"
    # the marker's own text is on the disk before it takes the name, and the name after it
    assert any(flush < i < named[0] for i in _where(trace, f"sync {MARKER}.tmp")), trace
    assert any(i > named[0] for i, (_m, command) in enumerate(trace) if command == f"sync {OPT}"), trace
    assert (tmp_path / "marker").read_text().splitlines()[0] == "spoolwarden-0.8.0-py3-none-any.whl"


def test_the_marker_is_gone_on_the_disk_before_the_old_program_is_removed(host, tmp_path):
    done, trace = _install(tmp_path, "old")
    assert done.returncode == 0, done.stdout + done.stderr
    removed = _where(trace, f"rm -rf {OPT}/venv")
    assert removed and trace[removed[0]][0] == "no", trace
    unmarked = next(i for i, (_m, command) in enumerate(trace) if command.startswith("rm -f " + MARKER))
    assert any(unmarked < i < removed[0] for i, (_m, c) in enumerate(trace) if c == f"sync {OPT}"), trace


def test_a_disk_that_cannot_take_the_files_leaves_no_marker(host, tmp_path):
    done, _trace = _install(tmp_path, "new", SYNC_FAILS="1")
    assert done.returncode != 0 and not (tmp_path / "marker").exists(), done.stdout + done.stderr
    assert "could not be written out to the disk" in done.stderr and "run the install command again" in done.stderr


def test_what_the_setup_puts_down_is_flushed_when_it_ends(tmp_path, monkeypatch, capsys):
    """`modules apply` runs after the marker: its packages, units and links are written out before it reports done."""
    for prefix in ("SPOOLWARDEN_", envnames.OLD_PREFIXES[1]):
        monkeypatch.delenv(prefix + "NO_SYSTEMD", raising=False)
    order: list = []
    monkeypatch.setattr(safe_fs, "flush_filesystems", lambda folders: order.append(list(folders)), raising=False)
    root = tmp_path / "root"
    apply.execute([Action("daemon_reload")], run=order.append, resources=tmp_path, root=root)
    assert order[0] == ["systemctl", "daemon-reload"] and len(order) == 2, order
    assert root / OPT.lstrip("/") in order[1] and root / "etc" / "systemd" / "system" in order[1]

    def full(_folders):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(safe_fs, "flush_filesystems", full, raising=False)
    with pytest.raises(apply.ApplyError, match="No space left"):
        apply.execute([Action("daemon_reload")], run=order.append, resources=tmp_path, root=root)
    assert "fix: check df -h" in capsys.readouterr().out


@pytest.mark.parametrize("disk_full", [False, True])
def test_the_hubs_packages_are_on_the_disk_before_the_record_changes(tmp_path, monkeypatch, capsys, disk_full):
    """The database client pip laid is written out after the last install (a second one here, after a repair) and
    before the record changes; a disk that does not take it is told, and the switch goes on."""
    for prefix in ("SPOOLWARDEN_", envnames.OLD_PREFIXES[1]):
        monkeypatch.delenv(prefix + "NO_SYSTEMD", raising=False)
    order: list = []    # installs, flushes and the record change, as they happen
    root = tmp_path / "root"

    def install(_ex):
        order.append("pip")
        if order.count("pip") == 1:
            raise RuntimeError("a package cut in two")

    def flush(folders):
        order.append(list(folders))
        if disk_full and list(folders) == [root / OPT.lstrip("/")]:
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(executor, "_enterprise_deps", install)
    monkeypatch.setattr(packages, "repair", lambda: ["psycopg"])
    monkeypatch.setattr(executor, "_datastore_record", lambda ex, recompute: order.append("record"))
    monkeypatch.setattr(safe_fs, "flush_filesystems", flush)
    apply.execute([Action("enterprise_deps"), Action("datastore_recompute")], run=order.append,
                  resources=tmp_path, root=root)
    assert order[:4] == ["pip", "pip", [root / OPT.lstrip("/")], "record"], order
    assert ("could not be written out to the disk" in capsys.readouterr().out) is disk_full


@pytest.mark.skipif(os.name == "nt", reason="a folder cannot be fsynced on Windows")
def test_the_kept_release_is_on_the_disk_before_the_old_copy_is_dropped(tmp_path, monkeypatch):
    src, store = tmp_path / "download", tmp_path / "releases"
    src.mkdir()
    for name in (release.tarball_names("0.8.0")[0], release.SUMS, release.SIG):
        (src / name).write_text(name)
    release.keep("0.8.0", src, store)    # an earlier copy of this version
    log: list[str] = []
    fsync, rmtree = os.fsync, shutil.rmtree

    def traced_fsync(fd):
        log.append("fsync " + os.readlink(f"/proc/self/fd/{fd}").removeprefix(str(store)))
        fsync(fd)

    def traced_rmtree(path, *a, **k):
        if Path(path) == store / "0.8.0":
            log.append("drop the old copy")
        rmtree(path, *a, **k)
    monkeypatch.setattr(os, "fsync", traced_fsync)
    monkeypatch.setattr(shutil, "rmtree", traced_rmtree)
    release.keep("0.8.0", src, store)
    drop = log.index("drop the old copy")
    for name in (release.tarball_names("0.8.0")[0], release.SUMS, release.SIG):
        assert f"fsync /.0.8.0.tmp/{name}" in log[:drop], log
    assert "fsync /.0.8.0.tmp" in log[:drop] and "fsync " in log[drop:], log


def test_status_says_nothing_while_the_update_is_still_running(tmp_path, monkeypatch):
    """`failed` is written before anything changes, so a running update looks cut until it ends."""
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    updates.store().mkdir(parents=True)
    monkeypatch.setattr(updates, "_installer_runs", lambda: False, raising=False)
    monkeypatch.setattr(updates, "_require_root", lambda: True)
    monkeypatch.setattr(updates.datastore_mode, "restore_held_text", lambda: None)
    updates._write_state(failed=updates.current_version())

    def shown() -> list[str]:
        return [row.fix for row in status._update_rows()]
    assert shown() == ["finish it: sudo spoolwarden update"]
    if os.name != "nt":
        during: list = []
        assert updates.finish(lambda: during.append(shown()) or 0) == 0
        assert during == [[]] and shown() == []


def test_status_asked_by_a_running_update_knows_it_runs_where_neither_the_lock_nor_the_installer_shows(tmp_path,
                                                                                                       monkeypatch):
    """A container lists no lock whose taker has ended, and the installer's command line may be cut off too."""
    monkeypatch.setenv("SPOOLWARDEN_OPT", str(tmp_path / "opt"))
    updates.store().mkdir(parents=True)
    monkeypatch.setattr(updates, "_installer_runs", lambda: False)
    monkeypatch.setattr(updates, "install_lock_held", lambda: False)
    updates._write_state(failed=updates.current_version())
    monkeypatch.setenv("SPOOLWARDEN_UPDATE", "1")    # what install.sh exports, inherited by the `status` it starts
    assert list(status._update_rows()) == []
    monkeypatch.delenv("SPOOLWARDEN_UPDATE")    # the run is over, cut: told at once
    assert [row.fix for row in status._update_rows()] == ["finish it: sudo spoolwarden update"]
