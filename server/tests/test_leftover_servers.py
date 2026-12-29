"""A killed run's PostgreSQL is stopped and its folder removed (tools/testenv_plugin/sw_leftovers.py); a live
run's server and an unmarked folder are never touched."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import sw_leftovers
import sw_pg

# the module starts real servers as an ordinary user and reads /proc
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() == 0,
                                reason="reads /proc, and initdb does not run as root")

PLUGIN = Path(sw_leftovers.__file__).parent  # where the child run imports the marking from

# a stand-in test run: marks a folder, starts a server in it, says so and waits to be killed
RUN = """
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import sw_leftovers
base, bins, mode = sw_leftovers.own(sys.argv[2]), sys.argv[3], sys.argv[4]
data = (base / "data") if mode == "inside" else base.with_name(base.name + "-data")
subprocess.run([bins + "/initdb", "-D", str(data), "-A", "trust", "-N", "--no-locale", "-E", "UTF8"],
               check=True, capture_output=True)
subprocess.run([bins + "/pg_ctl", "-D", str(data), "-l", str(base / "log"), "-w", "-o",
                f"-c listen_addresses='' -k {base}", "start"], check=True, stdin=subprocess.DEVNULL,
               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print("up", flush=True)
time.sleep(600)
"""


@pytest.fixture
def root():
    top = Path(tempfile.mkdtemp(prefix="swlo-"))  # short: a socket path has 108 bytes at most
    runs: list[subprocess.Popen] = []  # the stand-in runs, killed afterwards

    def start(base: Path, mode: str = "inside") -> subprocess.Popen:
        base.mkdir()
        run = subprocess.Popen([sys.executable, "-c", RUN, str(PLUGIN), str(base), str(sw_pg.find_pg_bin()[0]), mode],
                               stdout=subprocess.PIPE, text=True)
        runs.append(run)
        assert run.stdout.readline() == "up\n"
        return run

    try:
        yield top, start
    finally:
        for run in runs:
            run.kill()
            run.wait()
        for lock in top.rglob(".s.PGSQL.*.lock"):
            try:
                os.kill(int(lock.read_text().split()[0]), signal.SIGQUIT)
            except (OSError, ValueError):
                pass
        shutil.rmtree(top, ignore_errors=True)


def _server(folder: Path) -> int:
    return int(next(folder.glob(".s.PGSQL.*.lock")).read_text().split()[0])


def _runs(pid: int) -> bool:
    return sw_leftovers._started(pid) is not None


@pytest.mark.parametrize("layout", ["plain", "in-a-run-temp-folder", "data-outside"])
def test_a_killed_runs_server_is_stopped_and_a_live_runs_is_not(root, layout):
    top, start = root
    home = top / "sw-run.abc123" if layout == "in-a-run-temp-folder" else top
    home.mkdir(exist_ok=True)
    mode = "outside" if layout == "data-outside" else "inside"  # outside: only the socket is in the marked folder
    dead, live = start(home / "dead", mode), start(home / "live", mode)
    dead_pg, live_pg = _server(home / "dead"), _server(home / "live")
    dead.kill()
    dead.wait()
    assert _runs(dead_pg), "the server outlives its killed run, else there is nothing to test"

    assert sw_leftovers.sweep([top]) == [home / "dead"]

    assert not _runs(dead_pg) and not (home / "dead").exists()
    assert _runs(live_pg) and (home / "live").is_dir() and live.poll() is None


def test_an_unmarked_folder_and_a_reused_pid(root):
    top, _start = root
    plain, reused, mine = top / "plain", top / "reused", top / "mine"
    for folder in (plain, reused, mine):
        folder.mkdir()
    (reused / sw_leftovers.MARK).write_text(f"{os.getpid()} 1 {sw_leftovers._namespace()}\n")  # this pid, but a process that started at another time
    # a lock file naming a process that is not a server of that data folder: never signalled
    (reused / "postmaster.pid").write_text(f"{os.getpid()}\n{reused}\n")
    sw_leftovers.own(mine)

    assert sw_leftovers.sweep([top]) == [reused]

    assert plain.is_dir() and mine.is_dir()


def test_a_folder_marked_in_another_pid_namespace_is_left_alone(root):
    top, _start = root
    other, here = top / "other", top / "here"
    for folder, namespace in ((other, "pid:[1]"), (here, sw_leftovers._namespace())):
        folder.mkdir()
        (folder / sw_leftovers.MARK).write_text(f"{os.getpid()} 1 {namespace}\n")  # an owner that is gone here

    assert sw_leftovers.sweep([top]) == [here]
    assert other.is_dir()


def test_a_folder_that_cannot_be_removed_whole_stays_marked_and_is_not_listed(root):
    top, _start = root
    dead = top / "dead"
    held = dead / "held"  # read-only: what is in it cannot be removed
    held.mkdir(parents=True)
    (held / "x").write_text("x")
    (dead / sw_leftovers.MARK).write_text(f"{os.getpid()} 1 {sw_leftovers._namespace()}\n")
    held.chmod(0o500)
    try:
        assert sw_leftovers.sweep([top]) == []
        assert (dead / sw_leftovers.MARK).exists() and (held / "x").exists()
    finally:
        held.chmod(0o700)

    assert sw_leftovers.sweep([top]) == [dead] and not dead.exists()


# root in a user namespace that also holds the account's other ids, so that a folder can be given away without sudo
FAKE_ROOT = ["unshare", "--user", "--map-root-user", "--map-auto"]
# the script run as that root
GIVEN_AWAY = """  # marks a folder, gives it to account 1 and sweeps
import os, sys
sys.path.insert(0, sys.argv[1])
import sw_leftovers
folder = sys.argv[2]
os.mkdir(folder)
with open(os.path.join(folder, sw_leftovers.MARK), "w") as mark:
    mark.write(f"{os.getpid()} 1 {sw_leftovers._namespace()}")
os.chown(folder, 1, 1)
print([str(p) for p in sw_leftovers.sweep([os.path.dirname(folder)])] == [folder] and not os.path.exists(folder))
"""


def test_roots_sweep_takes_a_folder_it_gave_to_another_account(root):
    top, _start = root
    if subprocess.run([*FAKE_ROOT, "true"], capture_output=True).returncode:
        pytest.skip("this box gives the account no user namespace with more than one id")
    run = subprocess.run([*FAKE_ROOT, sys.executable, "-c", GIVEN_AWAY, str(PLUGIN), str(top / "dead")],
                         capture_output=True, text=True)
    assert run.stdout.strip() == "True", run.stderr
