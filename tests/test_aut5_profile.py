"""The sweep of left-over browser profiles (tests/aut5_profile.mjs) takes only those whose owner is proven gone. The real
drivers run with a stand-in browser, in a temp folder of the test's own; the sweeping run's clock stands two days ahead,
so every folder looks old to it."""
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent     # the tests folder, where the drivers live
MARK = "aut5-owner.json"                    # the file in a profile that names its owners
# Loaded into a driver before it runs: the browser is a Node process that says nothing, and the clock is AHEAD ms ahead.
STAND_IN = r"""
const cp = require("node:child_process"), { syncBuiltinESMExports } = require("node:module"), { spawn } = cp, now = Date.now;
const fs = require("node:fs"), ahead = Number(process.env.AHEAD || 0);
Date.now = () => now() + ahead;
cp.spawn = (exe, args, o) => {      // every browser it makes is noted in the file the test names, so that the test can end it
  const child = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { ...o, env: { ...process.env, NODE_OPTIONS: "" } });
  fs.appendFileSync(process.env.STAND_IN_PIDS, child.pid + "\n");
  return child;
};
let marks = 0, write = fs.writeFileSync;      // FAIL_SECOND_MARK: the second write of an owner mark (the browser's) fails, as a full disk would
fs.writeFileSync = (f, ...rest) => {
  if (process.env.FAIL_SECOND_MARK && String(f).endsWith("aut5-owner.json") && ++marks === 2) throw Object.assign(new Error("ENOSPC: no space left on device"), { code: "ENOSPC" });
  return write(f, ...rest);
};
syncBuiltinESMExports();
"""
TWO_DAYS = 2 * 24 * 3600 * 1000             # how far the sweeping run's clock is ahead, in ms
# every driver that makes a profile the sweep looks at, with the arguments it needs to start its browser
DRIVERS = {
    "hub_drive.mjs": ["--url", "http://127.0.0.1:1/", "--steps", "noop.js"],
    "page_drive.mjs": ["--url", "http://127.0.0.1:1/", "--script", "noop.js"],
    "aut5_run.mjs": ["--url", "http://127.0.0.1:1/", "--views", "#a"],
    "printers_flow_run.mjs": ["--url", "http://127.0.0.1:1/", "--flow", "forget"],
    "flash_walk.mjs": ["http://127.0.0.1:1/", "ctl.json", "code"],
    "../server/tests/alerts_ui/https_notify.mjs": ["--cert", "noop.js", "--key", "noop.js", "--mode", "flag"],
}


def _node():
    node = shutil.which("node")
    if not node:
        return None
    major = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v").split(".")[0]
    return node if major.isdigit() and int(major) >= 22 else None


pytestmark = pytest.mark.skipif(not _node(), reason="needs Node 22 or later")      # for the whole file: the drivers are Node programs


class Box:
    """A temp folder of its own, the drivers started in it, and the processes to end afterwards."""

    def __init__(self, root: Path):
        self.root, self.temp, self.procs, self.pids = root, root / "t", [], set()
        self.noted = root / "stand_in.pids"      # the stand-in browsers the drivers made, one number per line
        self.temp.mkdir()
        self.noted.write_text("", encoding="utf-8")
        (root / "noop.js").write_text("return 1;\n", encoding="utf-8")
        (root / "stand_in.cjs").write_text(STAND_IN + 'require("node:https").createServer = () => require("node:http").createServer();\nsyncBuiltinESMExports();\n',
                                           encoding="utf-8")

    def _env(self, **more):
        return {**os.environ, "NODE_OPTIONS": "--require=" + (self.root / "stand_in.cjs").as_posix(), "AUT5_BROWSER": _node(), "STAND_IN_PIDS": str(self.noted),
                **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(self.temp)), **more}

    def living(self, driver="page_drive.mjs"):
        """A driver that waits for its browser: its process and its profile folder, once the mark names both processes."""
        before = set(self.temp.iterdir())
        proc = subprocess.Popen([_node(), str(TESTS / driver), *DRIVERS[driver]], cwd=self.root, env=self._env(AUT5_START_MS="60000"),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and proc.poll() is None:
            for profile in set(self.temp.iterdir()) - before:
                try:
                    owners = json.loads((profile / MARK).read_text(encoding="utf-8"))["owners"]
                except (OSError, ValueError):
                    if driver == "page_drive.mjs" and not (TESTS / "aut5_profile.mjs").exists():
                        return proc, profile, []      # a driver that marks nothing
                    continue
                if len(owners) == 2:
                    self.pids.update(o["pid"] for o in owners)
                    return proc, profile, owners
            time.sleep(0.05)
        raise AssertionError(f"{driver} made no marked profile (exit {proc.poll()})")

    def sweep(self):
        """A whole AUT-5 run with the moved clock; its browser never answers, so it ends with exit 3 after its sweep."""
        r = subprocess.run([_node(), str(TESTS / "aut5_run.mjs"), *DRIVERS["aut5_run.mjs"]], cwd=self.root, capture_output=True, text=True,
                           timeout=60, env=self._env(AUT5_START_MS="200", AHEAD=str(TWO_DAYS)))
        assert r.returncode == 3, r.stdout + r.stderr
        return r.stderr

    def end(self, pid):
        os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
        for proc in self.procs:
            if proc.pid == pid:
                proc.wait(10)

    def close(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(10)
        self.pids.update(int(n) for n in self.noted.read_text(encoding="utf-8").split())      # also those a failed test never saw marked
        for pid in self.pids - {p.pid for p in self.procs}:
            try:
                self.end(pid)
            except OSError:
                pass      # ended already


@pytest.fixture
def box(tmp_path):
    b = Box(tmp_path)
    yield b
    b.close()


def _gone(path, seconds=10):
    deadline = time.monotonic() + seconds
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return not path.exists()


def _edit(profile, change):
    mark = json.loads((profile / MARK).read_text(encoding="utf-8"))
    change(mark)
    (profile / MARK).write_text(json.dumps(mark), encoding="utf-8")


def test_a_living_profile_survives_a_sweep_with_a_moved_clock(box):
    proc, profile, _ = box.living()
    box.sweep()
    assert proc.poll() is None and profile.exists(), "the profile of a living run was deleted"


@pytest.mark.parametrize("driver", DRIVERS)
def test_every_driver_marks_its_profile_with_itself_and_its_browser(box, driver):
    proc, profile, owners = box.living(driver)
    assert owners[0]["pid"] == proc.pid and owners[1]["pid"] != proc.pid
    assert all(o["start"] for o in owners), owners
    box.sweep()
    assert profile.exists(), "the profile of a living run was deleted"


def test_a_profile_goes_only_when_the_driver_and_its_browser_are_gone(box):
    proc, profile, owners = box.living()
    (profile / "Default").mkdir()
    (profile / "Default" / "x").write_text("x", encoding="utf-8")
    box.end(proc.pid)
    if os.name != "nt":      # Windows ends a child of Node with Node
        box.sweep()
        assert profile.exists(), "its browser still uses it"
        box.end(owners[1]["pid"])
    for _ in range(50):      # the system may take a moment to end it
        box.sweep()
        if not profile.exists():
            break
        time.sleep(0.1)
    assert not profile.exists(), "a dead run's profile was kept"


def test_a_number_that_another_process_has_now_does_not_keep_a_dead_profile(box):
    _, profile, _ = box.living()

    def older(mark):
        for o in mark["owners"]:      # the same numbers, held by processes that started at another time
            o["start"] = o["start"] - 3_600_000 if os.name == "nt" else str(int(o["start"]) - 1)
    _edit(profile, older)
    box.sweep()
    assert _gone(profile)


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux only: the start of the machine is part of the mark")
def test_a_restart_of_the_machine_ends_every_owner(box):
    _, profile, _ = box.living()
    _edit(profile, lambda mark: mark.update(boot="another start of this machine"))
    box.sweep()
    assert _gone(profile)


DEAD = 2 ** 22 + 1 if os.name != "nt" else 3      # a number no process has: above Linux's limit; Windows hands out multiples of 4
UNCLEAR = {     # what a mark may hold that proves nothing, though no process has the number in it
    "another machine": lambda m: m.update(host="another-machine"),
    "another system": lambda m: m.update(platform="another"),
    "no owners": lambda m: m.update(owners=[]),
    "a number that is none": lambda m: m.update(owners=[{"pid": -1, "start": "1"}]),
    "no machine name": lambda m: m.pop("host"),
    "no system": lambda m: m.pop("platform"),
    **({"another container": lambda m: m.update(space="pid:[1] time:[1]"), "start of the machine unknown": lambda m: m.update(boot=None)}
       if Path("/proc/self/stat").exists() else {}),
}


@pytest.mark.parametrize("case", [*UNCLEAR, None], ids=lambda c: c or "control")
def test_an_unclear_mark_keeps_the_folder(box, case):
    _, living, _ = box.living()
    profile = box.temp / "aut5-unclear"
    shutil.copytree(living, profile)
    _edit(profile, lambda m: m.update(owners=[{"pid": DEAD, "start": "1"}]))
    if case:
        _edit(profile, UNCLEAR[case])
    said = box.sweep()
    assert profile.exists() is bool(case)      # the same mark without the unclear part is a dead one
    assert (profile.name in said) is bool(case), said      # and a kept old folder is named


def test_folders_without_a_mark_stay_and_are_named_once(box):
    old = [box.temp / n for n in ("aut5-a", "aut5-b", "aut5-flash-c")]
    for d in old:
        d.mkdir()
    (old[1] / MARK).write_text("{", encoding="utf-8")      # half a mark is none
    other = box.temp / "someone-elses"
    other.mkdir()
    said = box.sweep()
    assert all(d.exists() for d in [*old, other])
    assert said.count("AUT-5: kept ") == 1 and "kept 3 old aut5-* folder(s)" in said


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@pytest.mark.skipif(os.name == "nt", reason="Windows ends a child of Node with Node")
def test_a_dead_driver_with_a_living_browser_is_named(box):
    proc, profile, owners = box.living()
    box.end(proc.pid)
    said = box.sweep()
    assert profile.exists() and profile.name in said and "driver gone" in said, said


def test_a_driver_killed_before_its_browser_was_marked_is_kept_and_named(box):
    _, living, _ = box.living()
    profile = box.temp / "aut5-unmarked-browser"
    shutil.copytree(living, profile)
    _edit(profile, lambda m: m.update(owners=m["owners"][:1], pending=True))
    _edit(profile, lambda m: m["owners"][0].update(pid=DEAD, start="1"))
    said = box.sweep()
    assert profile.exists() and profile.name in said, said


def test_a_new_mark_says_that_its_browser_is_coming(box):
    code = ('import { makeProfile, markBrowser, MARK } from %r; import { readFileSync } from "node:fs"; const d = makeProfile();'
            'const m = () => JSON.parse(readFileSync(d + "/" + MARK, "utf8")); const before = m();'
            'markBrowser(d, { pid: process.pid }); console.log(JSON.stringify([before.pending, m().pending, m().owners.length]));')
    r = subprocess.run([_node(), "--input-type=module", "-e", code % (TESTS / "aut5_profile.mjs").as_uri()], capture_output=True, text=True,
                       env={**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(box.temp))})
    assert json.loads(r.stdout) == [True, None, 2], r.stdout + r.stderr


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs a folder that its owner cannot empty (not root)")
def test_a_dead_profile_that_cannot_be_deleted_is_named(box):
    _, living, _ = box.living()
    profile = box.temp / "aut5-held"
    shutil.copytree(living, profile)
    _edit(profile, lambda m: m.update(owners=[{"pid": DEAD, "start": "1"}]))
    (profile / "Default").mkdir()
    (profile / "Default" / "x").write_text("x", encoding="utf-8")
    (profile / "Default").chmod(0o500)      # its file cannot be removed
    try:
        said = box.sweep()
        assert profile.exists() and profile.name in said and "could not be deleted" in said, said
    finally:
        (profile / "Default").chmod(0o700)


@pytest.mark.parametrize("driver", ["aut5_run.mjs", "hub_drive.mjs"])
def test_a_mark_that_cannot_be_written_leaves_no_browser(box, driver):
    r = subprocess.run([_node(), str(TESTS / driver), *DRIVERS[driver]], cwd=box.root, capture_output=True, text=True, timeout=60,
                       env=box._env(AUT5_START_MS="60000", FAIL_SECOND_MARK="1"))
    assert r.returncode != 0, r.stdout + r.stderr
    made = [int(n) for n in box.noted.read_text(encoding="utf-8").split()]
    assert made, "the stand-in browser was never started: " + r.stderr
    deadline = time.monotonic() + 10
    while any(_alive(p) for p in made) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not any(_alive(p) for p in made), "the browser was left running"
    assert not list(box.temp.glob("aut5-*")), "the profile was left"


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="Linux only: the guard of a killed driver")
def test_a_killed_driver_leaves_no_browser_and_no_folder(box):
    code = ('import { makeProfile, markBrowser } from %r; import { spawn } from "node:child_process"; const d = makeProfile();'
            'const p = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)", "--", "--user-data-dir=" + d], { stdio: "ignore" });'
            'markBrowser(d, p); console.log(d, p.pid); setInterval(() => {}, 1000);')
    proc = subprocess.Popen([_node(), "--input-type=module", "-e", code % (TESTS / "aut5_profile.mjs").as_uri()], stdout=subprocess.PIPE, text=True,
                            env={**os.environ, **dict.fromkeys(("TMPDIR", "TEMP", "TMP"), str(box.temp))})
    box.procs.append(proc)
    profile, browser = proc.stdout.readline().split()
    box.pids.add(int(browser))
    proc.kill()
    proc.wait(10)
    assert _gone(Path(profile)), "the folder of a killed run was left"
    with pytest.raises(OSError):      # its browser was ended and, having no parent left, collected
        for _ in range(100):
            os.kill(int(browser), 0)
            time.sleep(0.05)

