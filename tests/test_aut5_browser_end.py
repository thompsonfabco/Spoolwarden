"""AUT-5 runner and page driver end only their own browser (tests/aut5_browser_end.mjs endOwnBrowser): the tree kill runs
while the browser is still running and not after it has exited. The driver runs the real function on real child processes."""
import contextlib
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
# Loaded into a driver before it runs. Its browser is a plain Node process that only announces a DevTools port nobody
# listens on (or nothing, SILENT=1). NO_TASKKILL=1: taskkill gives up. NO_END=1: nothing ends the
# browser. BLOCK_READ=1: reading the port file never returns.
FAULTS = r"""
const cp = require("node:child_process"), fs = require("node:fs"), { syncBuiltinESMExports } = require("node:module");
const { spawn, spawnSync } = cp, { readFileSync } = fs, env = process.env;
cp.spawn = (exe, args, o) => {
  const profile = args.find((a) => a.startsWith("--user-data-dir=")).slice(16);
  fs.writeFileSync(profile + "/DevToolsActivePort", "1\n/devtools");
  const say = env.SILENT ? "" : "console.error('DevTools listening on ws://127.0.0.1:1/devtools');";
  const p = spawn(process.execPath, ["-e", say + "setInterval(() => {}, 1000)"], { ...o, env: { ...env, NODE_OPTIONS: "" } });
  fs.appendFileSync(env.PID_FILE, p.pid + "\n");
  if (env.NO_END) p.kill = () => false;
  return p;
};
cp.spawnSync = (cmd, ...a) => ((env.NO_TASKKILL || env.NO_END) && cmd === "taskkill" ? { status: null } : spawnSync(cmd, ...a));
fs.readFileSync = (f, ...a) => {
  if (env.BLOCK_READ && String(f).endsWith("DevToolsActivePort")) Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0);
  return readFileSync(f, ...a);
};
require("node:https").createServer = () => require("node:http").createServer();      // no certificate is needed here
syncBuiltinESMExports();
"""
NOTIFY = "../server/tests/alerts_ui/https_notify.mjs"      # the one driver that lives with the server tests
URL = ["--url", "http://127.0.0.1:1/"]      # a page nobody serves: no driver gets that far here
# each driver: its arguments, its exit code and a word of its error when the browser's port does not answer
DRIVERS = {
    "page_drive.mjs": ([*URL, "--script", "noop.js"], 2, "DevTools endpoint"),
    "aut5_run.mjs": ([*URL, "--views", "#a"], 2, "DevTools endpoint"),
    "hub_drive.mjs": ([*URL, "--steps", "noop.js"], 2, "DevTools endpoint"),
    "printers_flow_run.mjs": ([*URL, "--flow", "forget"], 2, "DevTools endpoint"),
    "flash_walk.mjs": (["http://127.0.0.1:1/", "ctl.json", "code"], 1, "DevTools endpoint"),
    NOTIFY: (["--cert", "noop.js", "--key", "noop.js", "--mode", "flag"], 1, "webSocketDebuggerUrl"),
}


def _node():
    node = shutil.which("node")
    if not node:
        return None
    major = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip().lstrip("v").split(".")[0]
    return node if major.isdigit() and int(major) >= 22 else None


@pytest.mark.skipif(not _node(), reason="needs Node 22 or later")
def test_cleanup_ends_only_a_running_browser():
    r = subprocess.run([_node(), str(TESTS / "aut5_browser_end_check.mjs")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("ok ") == 4, r.stdout


@pytest.mark.skipif(not _node(), reason="needs Node 22 or later")
@pytest.mark.parametrize("mode,want", [("hang_list", "waiting for /json/list"), ("hang_ws", "waiting for WebSocket open")])
def test_page_drive_bounds_dead_browser_endpoint(tmp_path, mode, want):
    import json
    import socket
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    held = []
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    if mode == "hang_list":
        port = srv.getsockname()[1]
        threading.Thread(target=lambda: held.append(srv.accept()[0]), daemon=True).start()
    else:
        ws_port = srv.getsockname()[1]
        threading.Thread(target=lambda: held.append(srv.accept()[0]), daemon=True).start()

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps([{"type": "page", "webSocketDebuggerUrl": f"ws://127.0.0.1:{ws_port}/p"}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        hs = ThreadingHTTPServer(("127.0.0.1", 0), H)
        port = hs.server_port
        threading.Thread(target=hs.serve_forever, daemon=True).start()

    script = tmp_path / "noop.js"
    script.write_text("return 1;\n", encoding="utf-8")
    t0 = time.monotonic()
    try:
        r = subprocess.run([_node(), str(TESTS / "page_drive.mjs"), "--url", "http://127.0.0.1:1/",
                            "--script", str(script), "--devtools-port", str(port), "--wait-timeout", "350"],
                           capture_output=True, text=True, timeout=15)
        assert time.monotonic() - t0 < 5.0
        assert r.returncode == 2 and want in r.stderr, r.stdout + r.stderr
    finally:
        for s in held:
            try:
                s.close()
            except OSError:
                pass
        srv.close()
        if mode != "hang_list":
            hs.shutdown()
            hs.server_close()


def _alive(pid: int) -> bool:
    """Whether the process still runs (a look only: os.kill with signal 0 would end it on Windows)."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    import ctypes
    k = ctypes.WinDLL("kernel32")
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x00100000, False, pid)                      # SYNCHRONIZE
    if not h:
        return False
    running = k.WaitForSingleObject(ctypes.c_void_p(h), 0) != 0    # 0: it has ended
    k.CloseHandle(ctypes.c_void_p(h))
    return running


def _run_with_faults(tmp_path, driver, **faults):
    """Run the driver with FAULTS; returns its result and whether a stand-in browser still runs. A driver that hangs is ended with it."""
    (tmp_path / "noop.js").write_text("return 1;\n", encoding="utf-8")
    (tmp_path / "faults.cjs").write_text(FAULTS, encoding="utf-8")
    pid_file = tmp_path / "browser.pid"
    env = {**os.environ, "NODE_OPTIONS": "--require=" + (tmp_path / "faults.cjs").as_posix(), "AUT5_BROWSER": _node(), "AUT5_START_MS": "1500",
           "AUT5_WAIT_MS": "350", "PID_FILE": str(pid_file), **faults}
    try:
        run = subprocess.run([_node(), str(TESTS / driver), *DRIVERS[driver][0]],
                             capture_output=True, text=True, timeout=40, cwd=tmp_path, env=env)
        pids = [int(p) for p in pid_file.read_text().split()]      # hub_drive.mjs starts a browser that failed again
        for _ in range(0 if "NO_END" in faults and os.name != "nt" else 50):      # the system may take a moment to end it
            if not any(map(_alive, pids)):
                break
            time.sleep(0.1)
        return run, any(map(_alive, pids))
    finally:
        for pid in map(int, pid_file.read_text().split() if pid_file.exists() else []):
            if _alive(pid):
                with contextlib.suppress(PermissionError):         # Windows says so when it is ending already
                    os.kill(pid, signal.SIGTERM)


@pytest.mark.skipif(os.name != "nt", reason="taskkill is Windows only")
@pytest.mark.skipif(not _node(), reason="needs Node 22 or later")
@pytest.mark.parametrize("driver", DRIVERS)
def test_a_driver_ends_when_taskkill_gives_up(tmp_path, driver):
    run, left = _run_with_faults(tmp_path, driver, NO_TASKKILL="1")
    _, code, word = DRIVERS[driver]
    assert run.returncode == code and word in run.stderr, run.stdout + run.stderr
    assert not left, "the browser stayed behind"


@pytest.mark.skipif(not _node(), reason="needs Node 22 or later")
@pytest.mark.parametrize("driver", DRIVERS)
def test_a_browser_that_cannot_be_ended_does_not_hold_a_driver(tmp_path, driver):
    run, left = _run_with_faults(tmp_path, driver, NO_END="1")
    _, code, word = DRIVERS[driver]
    assert run.returncode == code and word in run.stderr, run.stdout + run.stderr
    assert left is (os.name != "nt"), "Windows ends a child of Node with Node; elsewhere the browser has to be there still"


@pytest.mark.skipif(not _node(), reason="needs Node 22 or later")
@pytest.mark.parametrize("driver", DRIVERS)
@pytest.mark.parametrize("silent", [False, True], ids=["announced", "silent"])
def test_a_port_file_that_cannot_be_read_does_not_hold_a_driver(tmp_path, driver, silent):
    run, left = _run_with_faults(tmp_path, driver, BLOCK_READ="1", **({"SILENT": "1"} if silent else {}))
    want = (3, "no DevTools port after 1500 ms") if silent else DRIVERS[driver][1:]
    assert run.returncode == want[0] and want[1] in run.stderr, run.stdout + run.stderr
    assert not left, "the browser stayed behind"


@pytest.mark.skipif(not _node(), reason="needs Node 22 or later")
def test_the_end_of_a_run_keeps_its_whole_output_and_its_code(tmp_path):
    """The reader is slow on purpose: a plain process.exit() loses what is still waiting in the pipe."""
    script = tmp_path / "big.mjs"
    script.write_text(f"import {{ endRun }} from {json.dumps((TESTS / 'aut5_browser_end.mjs').as_uri())};\n"
                      "setInterval(() => {}, 1000);\nconsole.log('x'.repeat(4e6));\nconsole.error('last');\nendRun(1);\n", encoding="utf-8")
    p = subprocess.Popen([_node(), str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        time.sleep(1)
        out, err = p.communicate(timeout=30)
    finally:
        p.kill()
    assert p.returncode == 1 and len(out.strip()) == 4_000_000 and err.strip() == b"last"


@pytest.mark.skipif(not _node(), reason="needs Node 22 or later")
def test_hub_drive_uses_a_marked_profile_and_removes_it(tmp_path):
    temp = tmp_path / "temp"            # the driver's temp folder
    temp.mkdir()
    seen = tmp_path / "profile.txt"     # the profile folder and whether it carried its owner's mark at the browser's start
    look = ("cp.spawn = (exe, args, o) => {\n  const profile = args.find((a) => a.startsWith(\"--user-data-dir=\")).slice(16);\n"
            "  fs.appendFileSync(env.SEEN, profile + \"|\" + fs.existsSync(profile + \"/aut5-owner.json\") + \"\\n\");\n")
    start = "cp.spawn = (exe, args, o) => {\n  const profile = args.find((a) => a.startsWith(\"--user-data-dir=\")).slice(16);\n"
    assert start in FAULTS
    (tmp_path / "noop.js").write_text("return 1;\n", encoding="utf-8")
    (tmp_path / "faults.cjs").write_text(FAULTS.replace(start, look), encoding="utf-8")
    env = {**os.environ, "NODE_OPTIONS": "--require=" + (tmp_path / "faults.cjs").as_posix(), "AUT5_BROWSER": _node(),
           "AUT5_START_MS": "1500", "AUT5_WAIT_MS": "350", "PID_FILE": str(tmp_path / "browser.pid"), "SEEN": str(seen),
           "TMPDIR": str(temp), "TEMP": str(temp), "TMP": str(temp)}
    r = subprocess.run([_node(), str(TESTS / "hub_drive.mjs"), *DRIVERS["hub_drive.mjs"][0]],
                       capture_output=True, text=True, timeout=40, cwd=tmp_path, env=env)
    rows = [line.split("|") for line in seen.read_text(encoding="utf-8").splitlines()]
    assert rows, r.stdout + r.stderr
    assert all(Path(p).name.startswith("aut5-") and marked == "true" for p, marked in rows), rows
    for _ in range(50):                 # the guard of a killed browser finishes on its own
        if not any(temp.iterdir()):
            break
        time.sleep(0.1)
    assert not list(temp.iterdir()), list(temp.iterdir())
