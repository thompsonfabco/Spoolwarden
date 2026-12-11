// MR-AT-X0056: after Lock is pressed the Overview must not keep showing what only the code may see. The redacted read
// that Lock starts is held back (a slow Hub); the page is looked at right after the press and while that read is out.
const out = {};
location.hash = "#overview";
await until(() => $(".overview__checks") && chip() && !$(".chip--lock .skeleton__line") && window.__seen.some((s) => s.key.startsWith("GET")), "the Overview and its first read");
await until(() => !$('main [aria-busy="true"]:not(button)'), "the first read to settle");
await unlockWithCode();
await until(() => window.__seen.some((s) => s.key.startsWith("POST")), "the whole answer");
await sleep(500);
const words = secretWords();      // what only the whole answer says
if (!words || !words.length) throw new Error("PRECONDITION: the whole answer says nothing the redacted one does not; no oracle");
out.secret_words = words.slice(0, 12);
out.leaked_unlocked = leaked(words).slice(0, 12);          // must be non-empty: the page did show them while open
if (!out.leaked_unlocked.length) throw new Error("PRECONDITION: the open page never showed the whole answer");
window.__hold["GET /setup/api/overview"] = [];
await clickLockNow();
await until(() => SW.lock.state === "locked", "the page to lock");     // the confirm dialog applies it a tick later
out.state_after_click = SW.lock.state;
out.leaked_0ms = leaked(words).slice(0, 12);                          // within 100 ms of the lock taking effect
await sleep(1500);
out.leaked_1500ms_read_out = leaked(words).slice(0, 12);
const held = window.__hold["GET /setup/api/overview"];      // the redacted read, still out
delete window.__hold["GET /setup/api/overview"];
out.held_reads = held.length; held.forEach((f) => f());
await sleep(1500);
out.leaked_after_redacted_read = leaked(words).slice(0, 12);
return out;
