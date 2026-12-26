"""PC Sync starts Windows' own tools by their full path, never one lying in the current folder."""
import ctypes
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from sw_sync import __main__ as cli, prusa, studio, superslicer

PC_SYNC = Path(__file__).resolve().parents[1]      # what the child process imports sw_sync from
FOLDER = r"Q:\Win\System32"                        # what the stand-in for Windows answers
SLICERS = (studio.running, studio.orca_running, prusa.running, superslicer.running)      # one per slicer

# Asks both questions and notes each program started. The task is one every Windows has (only queried), so the real
# answer is True and a stand-in's is False.
CHILD = r"""
import json, subprocess
from sw_sync import __main__ as cli, studio
real, started = subprocess.run, []
def run(args, **kw):
    started.append(args[0])
    return real(args, **kw)
subprocess.run = run
cli.TASK_NAME = r"\Microsoft\Windows\Defrag\ScheduledDefrag"
answers = [studio._tasklist("no-such-program.exe"), cli._task_registered()]
print(json.dumps({"answers": answers, "started": started}))
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows looks in the current folder before System32")
def test_a_tool_in_the_working_folder_is_not_started(tmp_path):
    system = Path(os.environ["SystemRoot"]) / "System32"
    for name in ("tasklist.exe", "schtasks.exe"):
        shutil.copyfile(system / "hostname.exe", tmp_path / name)      # fails for these arguments
    env = {**os.environ, "PYTHONPATH": str(PC_SYNC)}
    env.pop("NoDefaultCurrentDirectoryInExePath", None)     # it would hide the fault
    child = subprocess.run([sys.executable, "-c", CHILD], cwd=tmp_path, env=env, capture_output=True, text=True,
                           timeout=60)
    assert child.returncode == 0, child.stderr
    got = json.loads(child.stdout)
    listed, registered = got["answers"]
    assert "no-such-program.exe" not in listed, got      # the stand-in fails, and a failure echoes the name
    assert registered is True, got
    assert [p.casefold() for p in got["started"]] == [
        str(system / name).casefold() for name in ("tasklist.exe", "schtasks.exe")], got


def _windows(monkeypatch, folder):
    """Say this is Windows and that GetSystemDirectoryW answers `folder` ("" = no answer); the commands started."""
    def get_system_directory(buffer, size):
        buffer.value = folder
        return len(folder)

    started = []
    kernel32 = SimpleNamespace(GetSystemDirectoryW=get_system_directory)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "run",
                        lambda args, **kw: started.append(args[0]) or subprocess.CompletedProcess(args, 0, stdout=""))
    return started


def test_the_three_calls_use_the_system_folder(monkeypatch):
    started = _windows(monkeypatch, FOLDER)
    assert not any(running() for running in SLICERS)
    assert set(started) == {FOLDER + r"\tasklist.exe"}
    started.clear()
    assert cli._task_registered() is True
    cli._drop_schedule()
    assert started == [FOLDER + r"\schtasks.exe"] * 2


def test_no_system_folder_starts_nothing(monkeypatch):
    started = _windows(monkeypatch, "")
    assert all(running() for running in SLICERS)
    assert cli._task_registered() is None
    cli._drop_schedule()
    assert started == []
