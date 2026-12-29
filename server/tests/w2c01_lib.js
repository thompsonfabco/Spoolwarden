// Shared helpers of the wave 2 lane c01 drive scripts (pasted in front of each). Real controls only.
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(look, what, ticks = 300) {
  for (let i = 0; i < ticks; i++) { const v = look(); if (v) return v; await sleep(100); }
  throw new Error("waited for " + what);
}
async function maybe(look, ticks) { try { return await until(look, "", ticks); } catch { return null; } }
const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];
const T = SW.t;      // the page's text lookup
const chip = () => $(".chip--lock");
const btnIn = (root, label) => $$("button", root).find((b) => b.textContent.trim() === label);
const calls = (part) => window.__calls.filter((c) => c.key.includes(part));
const pageUp = () => until(() => typeof S !== "undefined" && S && $(".chip--lock") && !$(".chip--lock .skeleton__line") && $("main"), "the page and its state");
async function unlockWithCode() {
  chip().click();
  const dlg = await until(() => { const d = $("dialog[open]"); return d && d.querySelector("input[name=code]") ? d : null; }, "the unlock dialog");
  const input = dlg.querySelector("input[name=code]");
  input.value = "__CODE__"; input.dispatchEvent(new Event("input", { bubbles: true }));
  btnIn(dlg, T("unlock_button")).click();
  await until(() => SW.lock.state === "unlocked", "the page to unlock");
  await until(() => !dlg.isConnected, "the unlock dialog to close");      // its close event moves the focus to the chip
}
function typeInto(input, value) { input.value = value; input.dispatchEvent(new Event("input", { bubbles: true })); input.dispatchEvent(new Event("change", { bubbles: true })); }
