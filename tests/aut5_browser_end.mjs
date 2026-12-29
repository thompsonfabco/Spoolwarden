// How a test run that started a browser starts, ends it and ends itself. Only that one browser is ended: its whole process
// tree (the browser's helper processes outlive a plain kill on Windows), and only while it is still running. Shared by
// the AUT-5 runner and the page drivers; no other process or folder is looked at.
import { spawnSync } from "node:child_process";

const asked = new WeakSet();      // browsers already told to end: never a second tree kill on a PID that may be reused
const PORT_LINE = /DevTools listening on ws:\/\/[^/\s]*:(\d+)\//;      // what Chrome, Edge and Chromium write to stderr once they listen

export const START_MS = Number(process.env.AUT5_START_MS || 30000);      // how long a browser may take to start

function killTree(proc) {
  if (process.platform === "win32") spawnSync("taskkill", ["/PID", String(proc.pid), "/T", "/F"], { stdio: "ignore", timeout: 5000 });
  else proc.kill("SIGKILL");
}

// `tree` is replaceable so a test can see whether it was called
export function endOwnBrowser(proc, tree = killTree) {
  if (!proc || !proc.pid || proc.exitCode !== null || proc.signalCode !== null || asked.has(proc)) return false;   // never started, gone or asked
  asked.add(proc);
  try { tree(proc); } catch { /* gone meanwhile */ }
  // taskkill can take longer than its limit on a busy machine: the browser itself is then ended through its own handle,
  // and its helpers end with it
  try { proc.kill("SIGKILL"); } catch { /* gone meanwhile */ }
  return true;
}

// The DevTools port the started browser announces on stderr; null when it exited or said nothing within limitMs. The port
// file in its profile is not read: on a busy Windows machine that read can block for minutes, which stops every timer of
// this process, and a blocked read in the background would keep the process from ending.
export function announcedPort(proc, limitMs) {
  return new Promise((res) => {
    let seen = "";
    const done = (port) => { clearTimeout(timer); proc.stderr.off("data", look); proc.off("exit", none); proc.off("error", none); res(port); };
    const none = () => done(null);
    const look = (d) => { seen += d; const m = PORT_LINE.exec(seen); if (m) done(m[1]); };
    const timer = setTimeout(none, limitMs);
    proc.stderr.on("data", look);
    proc.on("exit", none);
    proc.on("error", none);
  });
}

// Ends this process with `code` once all it printed has been handed over, whatever is still open (a browser that did not end).
export function endRun(code) {
  process.exitCode = code;
  process.stdout.write("", () => process.stderr.write("", () => process.exit(code)));
}
