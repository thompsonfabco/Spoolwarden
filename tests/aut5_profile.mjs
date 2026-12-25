// The profile folder of a test browser: who owns it, and when a folder that a killed run left behind may go. A folder is
// deleted only when every process named in its mark (the driver and its browser) is proven gone. Its age proves nothing:
// a run with a moved clock once took the profiles of living runs in a shared temp folder for old ones. In doubt it stays.
// Linux: the browser's helper processes outlive it and write into the profile again, so a run ends them before it removes
// its folder, and a guard process does both for a driver that was killed.
import { fork, spawnSync } from "node:child_process";
import { existsSync, lstatSync, mkdtempSync, readFileSync, readdirSync, readlinkSync, rmSync, writeFileSync } from "node:fs";
import { hostname, tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

export const PROFILE_PREFIX = "aut5-";      // every folder the sweep looks at starts with this
export const MARK = "aut5-owner.json";      // the mark, a file in the profile folder
const LATER_MS = 2000;      // Windows: a process made this much after the owner was seen running is another one with its number
const FILETIME_MS = 11644473600000;      // from 1601, where Windows starts counting (in 100 ns), to 1970
const HOUR_MS = 3600_000;      // an unmarked folder is named as left behind after this; never a reason to delete one
const GUARD = "--guard";      // the argument that starts this file as the guard of one profile
const SELF = fileURLToPath(import.meta.url);      // this file, for that start

const read = (file) => { try { return readFileSync(file, "utf8").trim(); } catch { return null; } };
const link = (file) => { try { return readlinkSync(file); } catch { return null; } };

// where a process number means something: this machine and, on Linux, this start of it and these namespaces
function place() {
  const linux = process.platform === "linux";
  return { platform: process.platform, host: hostname(), boot: linux ? read("/proc/sys/kernel/random/boot_id") : "",
    space: linux ? `${link("/proc/self/ns/pid")} ${link("/proc/self/ns/time")}` : "" };
}

// Linux: when the process started, in clock ticks since the machine did (no clock setting moves it); null when not readable
function startTicks(pid) {
  const stat = read(`/proc/${pid}/stat`);
  return stat && stat.slice(stat.lastIndexOf(")") + 2).split(" ")[19] || null;      // the name before it may hold spaces
}

// Elsewhere the mark holds a time at which the process was already running, by the system clock
const seenAt = () => Math.max(Date.now(), performance.timeOrigin + performance.now());
const identity = (pid, seen) => ({ pid, start: process.platform === "linux" ? startTicks(pid) : Math.ceil(seen) });

// A new profile folder, marked with this process. The mark already says that a browser is coming (pending): a driver killed
// between the browser's start and markBrowser leaves a mark that proves nothing about the browser, so the folder is kept.
// The folder's name stays short: Chrome puts a Unix socket in it.
export function makeProfile(prefix = PROFILE_PREFIX) {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  writeFileSync(join(dir, MARK), JSON.stringify({ ...place(), pending: true, owners: [identity(process.pid, performance.timeOrigin)] }));
  return dir;
}

// Adds the started browser to the mark: it can outlive a killed driver, and its folder is in use until it ends too.
export function markBrowser(dir, proc) {
  if (!proc.pid) return;      // it could not be started
  const mark = JSON.parse(readFileSync(join(dir, MARK), "utf8"));
  mark.owners.push(identity(proc.pid, seenAt()));
  delete mark.pending;
  writeFileSync(join(dir, MARK), JSON.stringify(mark));
  if (process.platform === "linux") guardProfile(dir, proc.pid);      // Windows ends a child of Node with Node
}

// A process of its own (no signal to the driver's group reaches it) that learns from its channel that the driver ended
function guardProfile(dir, browser) {
  const guard = fork(SELF, [GUARD, dir, String(browser)], { detached: true, stdio: ["ignore", "ignore", "ignore", "ipc"], execArgv: [], env: { ...process.env, NODE_OPTIONS: "" } });
  guard.on("error", () => {});      // without it the next sweep is what is left
  guard.unref();
  guard.channel?.unref();
}

// Linux: the running processes whose command line names this profile: its browser and the browser's helpers
function users(dir) {
  if (process.platform !== "linux") return [];
  const flag = `--user-data-dir=${dir}`;
  return readdirSync("/proc").filter((pid) => /^\d+$/.test(pid))
    .filter((pid) => (read(`/proc/${pid}/cmdline`) || "").split(/[\0 ]/).includes(flag)).map(Number);
}

// Ends them and waits until they are gone (at most 5 s)
function endUsers(dir) {
  for (let i = 0; i < 100; i++) {
    const pids = users(dir);
    if (!pids.length) return;
    for (const pid of pids) try { process.kill(pid, "SIGKILL"); } catch { /* gone meanwhile */ }
    Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 50);
  }
}

// For the run that made the folder: ends what still writes into it, then deletes it. Returns whether the folder is gone.
export function removeProfile(dir) {
  endUsers(dir);
  return deleteProfile(dir);
}

// Deletes the folder, the mark last: what a process still holds keeps its mark, and a later sweep can finish the work.
function deleteProfile(dir) {
  const gone = { recursive: true, force: true, maxRetries: 5, retryDelay: 200 };
  try {
    for (const name of readdirSync(dir)) if (name !== MARK) rmSync(join(dir, name), gone);
    rmSync(dir, gone);
  } catch { /* still held, or gone already */ }
  return !existsSync(dir);
}

function readMark(dir) {
  try {
    const mark = JSON.parse(readFileSync(join(dir, MARK), "utf8"));
    const ok = typeof mark.platform === "string" && typeof mark.host === "string" && Array.isArray(mark.owners) && mark.owners.length && mark.owners.every((o) => Number.isSafeInteger(o.pid) && o.pid > 0);
    return ok ? mark : null;
  } catch { return null; }
}

// Windows: when the processes with these numbers were made (ms); one that cannot be read is missing from the answer
function madeAt(pids) {
  const ask = `Get-Process -Id ${pids.join(",")} -ErrorAction SilentlyContinue | ForEach-Object { try { "$($_.Id) $($_.StartTime.ToFileTimeUtc())" } catch {} }`;
  const r = spawnSync("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", ask], { encoding: "utf8", timeout: 20000, windowsHide: true });
  return new Map((r.stdout || "").split(/\r?\n/).map((l) => l.trim().split(" ").map(Number)).filter(([pid, made]) => pid && made)
    .map(([pid, made]) => [pid, made / 10000 - FILETIME_MS]));
}

// "gone" (proven), "reused?" (Windows: its number is in use, the start time has to be asked for), "elsewhere" (a number
// of another machine or container) or "keep". The machine counts by its name: two machines with one name that share one
// temp folder could delete each other's living profiles; no such setup is known.
function ownerState(owner, mark, here) {
  if (mark.platform !== here.platform || mark.host !== here.host) return "elsewhere";
  if (here.platform === "linux") {
    if (!mark.boot || !here.boot) return "elsewhere";
    if (mark.boot !== here.boot) return "gone";      // this machine started again since
    if (mark.space !== here.space) return "elsewhere";      // a container's number
  }
  try { process.kill(owner.pid, 0); } catch (e) { if (e.code === "ESRCH") return "gone"; }      // a look only; EPERM: it runs
  if (here.platform === "win32") return Number.isFinite(owner.start) ? "reused?" : "keep";
  const now = here.platform === "linux" ? startTicks(owner.pid) : null;
  return now && owner.start && now !== owner.start ? "gone" : "keep";
}

// Deletes the profiles that killed runs left in the temp folder. A folder over an hour old that stays, for any reason but
// a living run, is named in one line per run, so that a person can look at it.
export function sweepDeadProfiles(say = console.error) {
  const root = tmpdir(), here = place(), asked = [];      // asked: folders whose owners' numbers are in use on Windows
  const kept = [];      // [folder, why] of the old folders that stay and are not a living run's
  const drop = (dir, name, old) => {      // a sweep ends no process: a folder that one still names stays
    if ((users(dir).length || !deleteProfile(dir)) && old) kept.push([name, "could not be deleted (something still holds it)"]);
  };
  for (const name of readdirSync(root)) {
    if (!name.startsWith(PROFILE_PREFIX)) continue;
    const dir = join(root, name);
    let info;
    try { info = lstatSync(dir); } catch { continue; }      // gone meanwhile
    if (!info.isDirectory()) continue;
    const old = info.mtimeMs < Date.now() - HOUR_MS, mark = readMark(dir);
    if (!mark) { if (old) kept.push([name, "no readable owner mark"]); continue; }
    const open = mark.owners.map((o) => [o, ownerState(o, mark, here)]).filter(([, state]) => state !== "gone");
    const driverGone = !open.some(([o]) => o === mark.owners[0]);      // its browser may live on
    if (!open.length && !mark.pending) drop(dir, name, old);
    else if (!open.length) { if (old) kept.push([name, "driver gone before its browser was marked: the browser may still run"]); }
    else if (old && open.some(([, state]) => state === "elsewhere")) kept.push([name, "owner mark from another machine or container"]);
    else if (old && driverGone && !open.every(([, state]) => state === "reused?")) kept.push([name, "driver gone, its browser still runs"]);
    else if (old && open.every(([, state]) => state === "reused?")) asked.push([dir, name, open.map(([o]) => o), driverGone]);      // a young one is in use: not worth asking
  }
  if (asked.length) {      // one question for all folders together
    const made = madeAt(asked.flatMap(([, , owners]) => owners.map((o) => o.pid)));
    for (const [dir, name, owners, driverGone] of asked) {
      if (owners.every((o) => made.get(o.pid) > o.start + LATER_MS)) drop(dir, name, true);
      else if (driverGone) kept.push([name, "driver gone, its browser still runs"]);
    }
  }
  if (!kept.length) return;
  const why = new Map();      // reason -> folders
  for (const [name, reason] of kept) why.set(reason, [...(why.get(reason) || []), name]);
  const named = [...why].map(([reason, names]) => `${reason}: ${names.slice(0, 5).join(", ")}${names.length > 5 ? ` and ${names.length - 5} more` : ""}`);
  say(`AUT-5: kept ${kept.length} old ${PROFILE_PREFIX}* folder(s) in ${root}; nothing shows that no run uses them. ${named.join("; ")}`);
}

// The guard: once its driver has ended, however it ended, ends that run's browser and removes the folder. A browser that
// runs and does not name the folder is not known to be this run's: both are left alone.
if (process.argv[1] === SELF && process.argv[2] === GUARD) {
  const [dir, browser] = [process.argv[3], Number(process.argv[4])];
  const finish = () => {
    let runs = true;
    try { process.kill(browser, 0); } catch (e) { runs = e.code !== "ESRCH"; }
    if (!runs || users(dir).includes(browser)) removeProfile(dir);
    process.exit(0);
  };
  if (process.connected) process.once("disconnect", finish);
  else finish();
}
