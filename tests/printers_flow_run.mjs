// Printers flow runner (S3.11 review fixes): drives the phone web app's Printers screen through one flow in a headless
// Chromium-family browser already on the machine (same launch and DevTools-over-WebSocket way as tests/aut5_run.mjs; Node 22+).
// Test-only: never shipped, never run on a Hub.
//
//   node tests/printers_flow_run.mjs --url http://127.0.0.1:8799/intake --flow add-found|add-klipper|add-guided|clear-slot|forget [--width 375]
//        [--browser <path>]
//
// Prints one JSON object: { flow, width, hash, title, h1, events, errors, ...flow facts }. Exit 0 when the run itself worked
// (the facts are for the test to judge), 2 when it did not (no browser, a call timed out), 3 when the browser cannot run here.
import { spawn } from "node:child_process";
import { START_MS, announcedPort, endOwnBrowser, endRun } from "./aut5_browser_end.mjs";
import { makeProfile, markBrowser, removeProfile } from "./aut5_profile.mjs";
import { connectToPage } from "./aut5_run.mjs";
import { existsSync } from "node:fs";

process.exitCode = 2;
const args = Object.fromEntries(process.argv.slice(2).reduce((acc, a, i, all) =>
  a.startsWith("--") ? [...acc, [a.slice(2), all[i + 1] && !all[i + 1].startsWith("--") ? all[i + 1] : "1"]] : acc, []));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function findBrowser() {
  if (args.browser) return args.browser;
  if (process.env.AUT5_BROWSER) return process.env.AUT5_BROWSER;
  const env = process.env;
  const roots = [env["ProgramFiles(x86)"], env.ProgramFiles, env.LOCALAPPDATA,
    ...["C:", "D:", "G:"].flatMap((d) => [`${d}\\Program Files (x86)`, `${d}\\Program Files`])].filter(Boolean);
  const win = roots.flatMap((r) => [`${r}\\Microsoft\\Edge\\Application\\msedge.exe`, `${r}\\Google\\Chrome\\Application\\chrome.exe`]);
  const nix = ["/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
    "/usr/bin/microsoft-edge", "/snap/bin/chromium", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"];
  return [...win, ...nix].find((p) => existsSync(p));
}

async function main() {
  const base = args.url, flow = args.flow, width = Number(args.width || 375);
  if (!base || !flow) { console.error("usage: --url <page> --flow add-found|add-klipper|add-guided|clear-slot|forget"); return 2; }
  const exe = findBrowser();
  if (!exe) { console.error("AUT-5: no Chrome, Edge or Chromium found (set AUT5_BROWSER)"); return 2; }
  const profile = makeProfile();
  const linux = process.platform === "linux" ? ["--no-sandbox", "--disable-dev-shm-usage"] : [];
  const proc = spawn(exe, ["--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "--no-first-run",
    "--no-default-browser-check", "--disable-extensions", "--disable-gpu", ...linux, "about:blank"], { stdio: ["ignore", "ignore", "pipe"], env: { ...process.env, TMPDIR: profile } });
  let browserErr = "", browserExit = null;
  proc.stderr.on("data", (d) => { browserErr = (browserErr + d).slice(-2000); });
  proc.on("exit", (code, signal) => { browserExit = signal || code; });
  proc.on("error", (e) => { browserExit = e.code || e.message; });
  const cleanup = () => {
    endOwnBrowser(proc);
    removeProfile(profile);
  };
  process.once("exit", cleanup);
  for (const sig of ["SIGINT", "SIGTERM"]) process.once(sig, () => { cleanup(); process.exit(2); });
  markBrowser(profile, proc);      // after the clean-up is in place: a mark that cannot be written must not leave the browser
  try {
    const port = await announcedPort(proc, START_MS);
    if (!port) { console.error(`AUT-5: the browser could not start (${exe}; ${browserExit === null ? `no DevTools port after ${START_MS} ms` : "it exited: " + browserExit})\n${browserErr.trim()}`); return 3; }
    const { ws } = await connectToPage(port);      // asks for the page again until it is there, and opens the socket twice
    let id = 0, origin = "";
    const waiting = new Map(), errors = [];
    ws.onmessage = (m) => {
      const msg = JSON.parse(m.data);
      if (msg.id && waiting.has(msg.id)) {
        const [res, rej, timer] = waiting.get(msg.id);
        waiting.delete(msg.id); clearTimeout(timer);
        msg.error ? rej(new Error(msg.error.message)) : res(msg.result);
      } else if (msg.method === "Fetch.requestPaused") {
        const r = msg.params.request, post = r.method === "POST";
        send("Fetch.continueRequest", { requestId: msg.params.requestId,
          ...(post ? { headers: [...Object.entries(r.headers).filter(([k]) => k.toLowerCase() !== "origin"), ["Origin", origin]].map(([name, value]) => ({ name, value })) } : {}) }).catch(() => {});
      } else if (msg.method === "Runtime.exceptionThrown") {
        const d = msg.params.exceptionDetails;
        errors.push((d.exception && d.exception.description) || d.text);
      }
    };
    ws.onclose = () => {      // the browser went away: every call still waiting fails the run
      for (const [, rej, timer] of waiting.values()) { clearTimeout(timer); rej(new Error("the browser closed")); }
      waiting.clear();
    };
    const send = (method, params = {}) => new Promise((res, rej) => {
      if (ws.readyState !== WebSocket.OPEN) { rej(new Error("the browser closed")); return; }
      const n = ++id, timer = setTimeout(() => { waiting.delete(n); rej(new Error(`${method} timed out`)); }, 30000);
      waiting.set(n, [res, rej, timer]);
      ws.send(JSON.stringify({ id: n, method, params }));
    });
    const evaluate = async (expression) => {
      const r = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
      if (r.exceptionDetails) {      // say what was on the page
        const d = r.exceptionDetails, seen = await send("Runtime.evaluate", { expression: "location.href + ' | ' + document.body.innerText.slice(0, 300)", returnByValue: true });
        throw new Error(`${d.text} ${(d.exception && d.exception.description) || ""} in ${expression.slice(0, 60)} on ${seen.result.value}`);
      }
      return r.result.value;
    };
    await send("Page.enable"); await send("Runtime.enable");
    // the Hub accepts a change only from an https page of its own address; the test server speaks plain http, so a POST gets that Origin here
    await send("Fetch.enable", { patterns: [{ requestStage: "Request" }] });
    origin = "https://" + new URL(base).host;
    await send("Emulation.setDeviceMetricsOverride", { width, height: 900, deviceScaleFactor: 1, mobile: width <= 600 });
    const load = async (hash) => {
      await send("Page.navigate", { url: base + hash });
      for (let i = 0; i < 600 && (await evaluate("document.readyState")) !== "complete"; i++) await sleep(50);
    };
    // what the page does with its address: every popstate and hashchange, in order
    const watch = `window.__ev = []; for (const k of ["popstate", "hashchange"]) addEventListener(k, () => __ev.push(k + ":" + location.hash)); 1`;
    const until = async (test, ms = 8000) => { for (let t = 0; t < ms; t += 100) { if (await evaluate(test)) return true; await sleep(100); } return false; };
    // a sheet field, set the way typing does
    const fill = (n, v) => evaluate(`(() => { const i = document.querySelectorAll("dialog[open] input:not([type=hidden]):not([type=search])")[${n}];
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(i, ${JSON.stringify(v)}); i.dispatchEvent(new Event("input", { bubbles: true })); return !!i; })()`);
    const click = (sel) => evaluate(`(() => { const b = document.querySelector(${JSON.stringify(sel)}); if (b) b.click(); return !!b; })()`);
    const facts = {};

    await load("#printers");
    if (flow === "forget") {
      // the printer opened last is expanded when the list opens without an address for one (tablets); on a phone it is opened by address
      const serial = await evaluate(`new Promise((r) => { const l = setInterval(() => { const a = document.querySelector(".pcard__name"); if (a) { clearInterval(l); r(decodeURIComponent(a.getAttribute("href").split("/")[1] || "")); } }, 50); })`);
      facts.serial = serial;
      await evaluate(`localStorage.setItem("spoolwarden.printer", ${JSON.stringify(serial)})`);
      if (width > 600) { await send("Page.reload"); await sleep(300); for (let i = 0; i < 600 && (await evaluate("document.readyState")) !== "complete"; i++) await sleep(50); }
      else await load("#printers/" + serial);
    }
    await until(`!!document.querySelector(".pcard")`);
    await evaluate(watch);
    await sleep(500);

    if (flow === "add-found" || flow === "add-klipper" || flow === "add-guided") {
      // the sheet's Back lands late (as on a slow phone): an address set before it lands is taken back with it
      await evaluate(`{ const back = history.back.bind(history); history.back = () => { setTimeout(back, 700); }; 1 }`);
      facts.cardsBefore =await evaluate(`document.querySelectorAll(".pitem").length`);
      // the guided sheet: a found printer opens it at its details, Add klipper at "Which printer?"; Add printer, then "Map its slots now?"
      if (flow === "add-found") {
        facts.opened = await click(`[data-action="add-found"]`);
        await until(`!!document.querySelector("dialog[open] [data-action=add]")`);
        await fill(1, "12345678");
      } else if (flow === "add-guided") {
        // the found list first (the Klipper search), then a test that fails, then Add anyway
        facts.opened = await click(`[data-action="add-klipper"]`);
        facts.foundRow = await until(`[...document.querySelectorAll("dialog[open] .pfound__row")].some((r) => r.innerText.includes("Shelf Voron"))`);
        facts.foundText = await evaluate(`(document.querySelector("dialog[open] .pfound") || {}).innerText || ""`);
        await evaluate(`[...document.querySelectorAll("dialog[open] .pfound__row")].find((r) => r.innerText.includes("Shelf Voron")).querySelector("[data-action=use]").click()`);
        await until(`!!document.querySelector("dialog[open] [data-action=add]")`);
        facts.addressFilled = await evaluate(`document.querySelectorAll("dialog[open] input")[0].value`);
        await click(`dialog[open] [data-action=add]`);
        facts.failed = await until(`!!document.querySelector("dialog[open] [data-action=add-anyway]:not([hidden])")`);
        await until(`!!document.querySelector("dialog[open] .result[data-state=bad] .result__text")`);     // the words follow the mark a moment later
        facts.failText = await evaluate(`(document.querySelector("dialog[open] .result[data-state=bad]") || {}).innerText || ""`);
        facts.cardsDuringFail = await evaluate(`document.querySelectorAll(".pitem").length`);
        await click(`dialog[open] [data-action=add-anyway]`);
      } else {
        facts.opened = await click(`[data-action="add-klipper"]`);
        await until(`!!document.querySelector("dialog[open] [data-action=type-klipper]")`);
        await click(`dialog[open] [data-action=type-klipper]`);
        await until(`!!document.querySelector("dialog[open] [data-action=add]")`);
        await fill(0, "192.0.2.77");
      }
      if (flow !== "add-guided") await click(`dialog[open] [data-action=add]`);
      facts.mapAsked = await until(`!!document.querySelector("dialog[open] [data-action=later]")`);
      await click(`dialog[open] [data-action=later]`);
      await until(`!document.querySelector("dialog[open]")`);
      await sleep(1500);
      facts.sheetLeft = await evaluate(`(document.querySelector("dialog[open]") || {}).innerText || ""`);
      facts.added = await evaluate(`document.body.innerText.includes("Added.")`);
      facts.toasts = await evaluate(`[...document.querySelectorAll(".toast__text")].map((e) => e.textContent)`);       // what the Klipper listener said, when it said anything
      facts.cardsAfter = await evaluate(`document.querySelectorAll(".pitem").length`);
    } else if (flow === "clear-slot") {
      // Clear slot is on every slot, with or without a spool; the dry run is read, a sheet asks, the real call answers
      const serial = await evaluate(`decodeURIComponent(document.querySelector(".pcard__name").getAttribute("href").split("/")[1] || "")`);
      await load("#printers/" + serial);
      await until(`document.querySelectorAll(".pslot").length >= 4`, 12000);
      facts.clearButtons = await evaluate(`document.querySelectorAll(".pslot [data-action=clear-slot]").length`);
      facts.unloadButtons = await evaluate(`document.querySelectorAll(".pslot [data-action=unload]").length`);
      await click(`.pslot [data-action=clear-slot]`);
      await until(`!!document.querySelector("dialog[open]")`);
      facts.sheet = await evaluate(`document.querySelector("dialog[open]").innerText`);
      await evaluate(`document.querySelector("dialog[open] button[type=submit]").click()`);
      await until(`!document.querySelector("dialog[open]")`);
      await until(`[...document.querySelectorAll(".pslot .result__text")].some((e) => e.textContent.includes("cleared"))`, 5000);
      facts.line = await evaluate(`[...document.querySelectorAll(".pslot .result__text")].map((e) => e.textContent).join(" | ")`);
    } else if (flow === "forget") {
      if (!(await until(`!!document.querySelector('[data-action="forget"]')`, 12000))) {
        throw new Error("no Forget button: " + await evaluate(`location.hash + " | " + document.body.innerText.slice(0, 600).replace(/\\s+/g, " ")`));
      }
      facts.hashBefore = await evaluate("location.hash");
      facts.openBefore = await evaluate(`!!document.querySelector(".printer") && !document.querySelector(".printer").hidden`);
      await evaluate(`document.querySelector('[data-action="forget"]').click()`);
      await until(`!!document.querySelector("dialog[open]")`);
      await evaluate(`document.querySelector("dialog[open] button[type=submit]").click()`);
      await until(`!document.querySelector("dialog[open]")`);
      await sleep(1500);
      facts.openAfter = await evaluate(`!!document.querySelector(".printer") && !document.querySelector(".printer").hidden && document.querySelector(".printer").childElementCount > 0`);
      facts.cardsAfter = await evaluate(`[...document.querySelectorAll(".pcard__name")].map((a) => a.textContent)`);
      facts.has404 = await evaluate(`document.body.innerText.includes("404")`);
    } else if (flow === "waiting") {
      // a slot with an assignment waiting for it to load (sl.pending) says so in its row
      const serial = await evaluate(`decodeURIComponent(document.querySelector(".pcard__name").getAttribute("href").split("/")[1] || "")`);
      await load("#printers/" + serial);
      await until(`document.querySelectorAll(".pslot").length >= 4`, 12000);
      facts.rows = await evaluate(`[...document.querySelectorAll(".pslot")].map((r) => ({ label: r.querySelector(".pslot__label").textContent, name: r.querySelector(".pslot__name").textContent, detail: [...r.querySelectorAll(".pslot__text .muted")].map((m) => m.textContent), waiting: [...r.querySelectorAll(".pslot__waiting")].map((m) => m.textContent) }))`);
    } else if (flow === "unknown") {
      await load("#printers/NOPE123");
      await sleep(1500);
    }
    const out = { flow, width, ...facts,
      hash: await evaluate("location.hash"), title: await evaluate("document.title"),
      h1: await evaluate(`(document.querySelector(".page-head__title") || {}).textContent`),
      events: await evaluate("window.__ev"), errors,
      sideways: await evaluate(`document.documentElement.scrollWidth > document.documentElement.clientWidth`),
      body: flow === "unknown" ? await evaluate("document.body.innerText") : undefined };
    console.log(JSON.stringify(out, null, 1));
    ws.close();
    return 0;
  } finally {
    cleanup();
  }
}

main().then(endRun, (e) => { console.error("AUT-5:", e.message); endRun(2); });
