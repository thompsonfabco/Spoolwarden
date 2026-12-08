import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

// `openScreen` is read from the page script itself: the script needs a browser to load whole.
const source = fs.readFileSync(new URL("../server/spoolwarden/setup_static/setup_inventory_screens.js", import.meta.url), "utf8");
const start = source.indexOf("export function openScreen");   // where the function begins
const fn = source.slice(start, source.indexOf("\n}", start) + 2).replace("export ", "");   // its source, without "export"
const openScreen = new Function(`${fn}; return openScreen;`)();   // the function under test

// A group root holding the named screens; `seen` lists the ones scrolled to.
function group(names, seen) {
  return { querySelector: (q) => {
    const name = /data-screen="(.*)"/.exec(q)[1];
    return names.includes(name) ? { scrollIntoView: () => seen.push(name), querySelector: () => null } : null;
  } };
}

test("a screen of the inventory group survives the backups group being drawn first", () => {
  const seen = [];
  globalThis.__swScreen = "import";
  openScreen(group(["restore"], seen));          // the backups group's microtask runs first
  assert.equal(globalThis.__swScreen, "import");
  openScreen(group(["import", "fields"], seen)); // then the inventory group
  assert.deepEqual(seen, ["import"]);
  assert.equal(globalThis.__swScreen, "");
});

test("#backup/restore still lands on the restore screen", () => {
  const seen = [];
  globalThis.__swScreen = "restore";
  openScreen(group(["restore"], seen));
  assert.deepEqual(seen, ["restore"]);
  assert.equal(globalThis.__swScreen, "");
});
