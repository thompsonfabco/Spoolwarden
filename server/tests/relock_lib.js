// Shared helpers for the X0056 / X0134 drive scripts (pasted in front of each). Real controls only: the lock chip, the
// unlock dialog with the setup code, the "Lock now" confirm.
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(look, what) {
  for (let i = 0; i < 300; i++) { const v = look(); if (v) return v; await sleep(100); }
  throw new Error("waited for " + what);
}
const $ = (s, root = document) => root.querySelector(s);
const T = SW.t;      // the page's text lookup
const chip = () => $(".chip--lock");
const btnIn = (dlg, label) => [...dlg.querySelectorAll("button")].find((b) => b.textContent.trim() === label);
async function unlockWithCode() {
  chip().click();
  const dlg = await until(() => { const d = $("dialog[open]"); return d && d.querySelector("input[name=code]") ? d : null; }, "the unlock dialog");
  const input = dlg.querySelector("input[name=code]");
  input.value = "__CODE__"; input.dispatchEvent(new Event("input", { bubbles: true }));
  btnIn(dlg, T("unlock_button")).click();
  await until(() => SW.lock.state === "unlocked", "the page to unlock");
}
async function clickLockNow() {
  chip().click();
  const dlg = await until(() => { const d = $("dialog[open]"); return d && btnIn(d, T("lock_now")) ? d : null; }, "the Lock now dialog");
  btnIn(dlg, T("lock_now")).click();
}
// what the whole (code) answer says that the redacted one does not, word by word, row by row
function secretWords() {
  const whole = window.__seen.find((s) => s.key === "POST /setup/api/overview" && s.body && !s.body.redacted);
  const red = window.__seen.find((s) => s.key === "GET /setup/api/overview" && s.body && s.body.redacted);
  if (!whole || !red) return null;
  const words = new Set();
  whole.body.rows.forEach((r, i) => {
    const other = red.body.rows[i] ? (red.body.rows[i].text + " " + (red.body.rows[i].fix || "")) : "";
    for (const w of (r.text + " " + (r.fix || "")).split(/\s+/)) if (w.length >= 4 && !other.includes(w)) words.add(w);
  });
  return [...words];
}
// every text and attribute value of the Overview section, the accessibility tree's raw material
function overviewText() {
  const root = $(".overview__checks") || $("main");
  const attrs = [...root.querySelectorAll("*")].flatMap((e) => [...e.attributes].map((a) => a.value));
  return root.textContent + " " + attrs.join(" ");
}
const leaked = (words) => words.filter((w) => overviewText().includes(w));
